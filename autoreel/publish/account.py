"""Accounts: Instagram accounts and YouTube channels (for example English, Telugu and
Hindi channels on each).

Every account is saved in data/secrets/accounts.json (data/ is never committed):
its Instagram ID, token, language and its own posting times. Each video belongs
to one account; videos without one use the default account.

- Unified login system-user tokens never expire, and one token can post to every
  Instagram account in the same Meta business portfolio.
- Instagram-login tokens last 60 days; we refresh them automatically.

The older single-account file (data/secrets/instagram.json) is moved over
automatically the first time, as the "english" account.

YouTube channels are accounts too (platform "youtube"): `user_id` is the channel ID and
`access_token` keeps the channel's refresh token. They can have their own part lengths
(e.g. 18-22 minutes) and keep the video's original shape instead of cropping it.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

from autoreel.config import Settings, get_settings
from autoreel.publish.instagram import InstagramClient, InstagramError

REFRESH_AFTER = timedelta(days=7)
LANGUAGES = {"en": "English", "te": "Telugu", "hi": "Hindi"}
PLATFORMS = ("instagram", "youtube")
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")


@dataclass
class Account:
    user_id: str  # Instagram account ID used for publishing
    username: str
    access_token: str
    saved_at: datetime
    host: str = "graph.facebook.com"
    key: str = "english"  # short name: also the inbox folder (data/inbox/<key>)
    label: str = ""  # shown in messages, e.g. "Telugu"
    language: str = "en"  # spoken language of the videos: en, te or hi
    caption_language: str = ""  # language of captions; "" = same as the videos
    publish_times: str = ""  # "" = AUTOREEL_PUBLISH_TIMES from .env
    max_per_day: int = 0  # 0 = AUTOREEL_PUBLISH_MAX_PER_DAY
    per_series_per_day: int = 0  # 0 = AUTOREEL_PUBLISH_PER_SERIES_PER_DAY
    extra: dict = field(default_factory=dict)
    platform: str = "instagram"  # "instagram" or "youtube"
    clip_min_seconds: float = 0.0  # 0 = AUTOREEL_CLIP_MIN_SECONDS
    clip_preferred_seconds: float = 0.0
    clip_max_seconds: float = 0.0
    layout: str = ""  # "" = AUTOREEL_RENDER_LAYOUT; "original" = keep the video's shape
    privacy: str = ""  # YouTube only: private, unlisted or public ("" = AUTOREEL_YOUTUBE_PRIVACY)

    @property
    def is_youtube(self) -> bool:
        return self.platform == "youtube"

    @property
    def platform_name(self) -> str:
        return "YouTube" if self.is_youtube else "Instagram"

    @property
    def name(self) -> str:
        return self.label or self.key.title()

    def youtube_privacy(self, settings: Settings) -> str:
        return self.privacy or settings.youtube_privacy

    @property
    def writes_in(self) -> str:
        return self.caption_language or self.language

    def times(self, settings: Settings) -> str:
        return self.publish_times or settings.publish_times

    def daily_max(self, settings: Settings) -> int:
        wanted = self.max_per_day or settings.publish_max_per_day
        return max(1, min(wanted, settings.publish_hard_max_per_day))

    @property
    def is_paused(self) -> bool:
        """Only this channel is stopped (from Telegram); the others go on."""
        return bool(self.extra.get("paused"))

    @property
    def style(self) -> str:
        """What new videos become: "story" (Part 1, 2, 3) or "clips" (the best moments)."""
        return "clips" if self.extra.get("style") == "clips" and not self.is_youtube else "story"

    def approval(self, settings: Settings) -> str:
        """'ask' = you approve every video first, 'auto' = parts are approved by themselves."""
        chosen = self.extra.get("approval")
        if chosen in ("ask", "auto"):
            return chosen
        return "auto" if settings.autopilot_mode == "full" else "ask"

    def series_daily_max(self, settings: Settings) -> int:
        return self.per_series_per_day or settings.publish_per_series_per_day


def _registry_path(settings: Settings):
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    return settings.secrets_dir / "accounts.json"


def _legacy_path(settings: Settings):
    return settings.secrets_dir / "instagram.json"


def _to_dict(account: Account) -> dict:
    data = asdict(account)
    data["saved_at"] = account.saved_at.isoformat()
    return data


def _from_dict(data: dict) -> Account:
    data = dict(data)
    data["saved_at"] = datetime.fromisoformat(data["saved_at"])
    known = Account.__dataclass_fields__
    return Account(**{k: v for k, v in data.items() if k in known})


def _read(settings: Settings) -> dict:
    path = _registry_path(settings)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    legacy = _legacy_path(settings)
    if legacy.exists():  # move the old single account over, once
        old = json.loads(legacy.read_text(encoding="utf-8"))
        account = Account(
            str(old["user_id"]),
            old.get("username", ""),
            old["access_token"],
            datetime.fromisoformat(old["saved_at"]),
            old.get("host", "graph.instagram.com"),
            key="english",
            label="English",
            language="en",
        )
        data = {"default": account.key, "accounts": [_to_dict(account)]}
        _write(data, settings)
        return data
    return {"default": "", "accounts": []}


def _write(data: dict, settings: Settings) -> None:
    path = _registry_path(settings)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def list_accounts(settings: Settings | None = None) -> list[Account]:
    """Every connected account, the default one first."""
    data = _read(settings or get_settings())
    accounts = [_from_dict(a) for a in data.get("accounts", [])]
    default = data.get("default")
    return sorted(accounts, key=lambda a: a.key != default)


def get_account(key: str, settings: Settings | None = None) -> Account | None:
    key = (key or "").strip().lower()
    return next((a for a in list_accounts(settings) if a.key == key), None)


def default_account(settings: Settings | None = None) -> Account | None:
    accounts = list_accounts(settings)
    return accounts[0] if accounts else None


def save_account(account: Account, settings: Settings | None = None, make_default=False) -> None:
    """Add or update one account (matched by key)."""
    settings = settings or get_settings()
    if not KEY_PATTERN.match(account.key):
        raise InstagramError(
            f"'{account.key}' can't be an account name: use small letters, e.g. telugu"
        )
    if account.language not in LANGUAGES:
        raise InstagramError(f"Language must be one of: {', '.join(LANGUAGES)}")
    if account.platform not in PLATFORMS:
        raise InstagramError(f"Platform must be one of: {', '.join(PLATFORMS)}")
    data = _read(settings)
    others = [a for a in data.get("accounts", []) if a.get("key") != account.key]
    data["accounts"] = [*others, _to_dict(account)]
    if make_default or not data.get("default"):
        data["default"] = account.key
    _write(data, settings)


def remove_account(key: str, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    data = _read(settings)
    data["accounts"] = [a for a in data.get("accounts", []) if a.get("key") != key]
    if data.get("default") == key:
        data["default"] = data["accounts"][0]["key"] if data["accounts"] else ""
    _write(data, settings)


# What stays with the folder name when two accounts are swapped: the name and languages.
_KEPT_ON_SWAP = ("key", "language", "caption_language")


def _two_accounts(first: str, second: str, settings: Settings):
    a, b = get_account(first, settings), get_account(second, settings)
    if a is None or b is None:
        missing = first if a is None else second
        raise InstagramError(f"No account called '{missing}'. See: python -m autoreel.cli accounts")
    if a.key == b.key:
        raise InstagramError("Give two different accounts.")
    if a.platform != b.platform:
        raise InstagramError("Only two Instagram accounts (or two YouTube channels) can swap.")
    return a, b


def _swap_saved(a, b, settings: Settings) -> None:
    da, db = _to_dict(a), _to_dict(b)
    new_a = {**db, **{k: da[k] for k in _KEPT_ON_SWAP}}
    new_b = {**da, **{k: db[k] for k in _KEPT_ON_SWAP}}
    data = _read(settings)
    data["accounts"] = [
        new_a if x.get("key") == a.key else new_b if x.get("key") == b.key else x
        for x in data.get("accounts", [])
    ]
    _write(data, settings)


def _swap_videos(key_a: str, key_b: str) -> int:
    from autoreel.database import session_scope
    from autoreel.models import VideoAccount

    other = {key_a: key_b, key_b: key_a}
    moved = 0
    with session_scope() as session:
        for row in session.query(VideoAccount).all():
            if row.account_key in other:
                row.account_key = other[row.account_key]
                moved += 1
    return moved


def _swap_inbox(key_a: str, key_b: str, settings: Settings) -> int:
    """Files still waiting in the inbox folders (and best clips folders) of both accounts."""
    from autoreel.automation.pipeline import BEST_CLIPS_FOLDER

    moved = _swap_folders(settings.inbox_dir / key_a, settings.inbox_dir / key_b)
    clips_a = settings.inbox_dir / key_a / BEST_CLIPS_FOLDER
    clips_b = settings.inbox_dir / key_b / BEST_CLIPS_FOLDER
    return moved + _swap_folders(clips_a, clips_b)


def _swap_folders(folder_a, folder_b) -> int:
    """Files still waiting in the two inbox folders follow their real account too."""
    import shutil

    swap = folder_a.parent / f".swap-{folder_a.name}"
    for folder in (folder_a, folder_b, swap):
        folder.mkdir(parents=True, exist_ok=True)
    moved = 0
    for path in list(folder_a.iterdir()):
        if path.is_file():
            shutil.move(str(path), swap / path.name)
    for path in list(folder_b.iterdir()):
        if path.is_file():
            shutil.move(str(path), folder_a / path.name)
            moved += 1
    for path in list(swap.iterdir()):
        shutil.move(str(path), folder_b / path.name)
        moved += 1
    swap.rmdir()
    return moved


def _now_line(key: str, settings: Settings) -> str:
    acc = get_account(key, settings)
    return (
        f"{acc.key}: now @{acc.username} ({acc.name}), {LANGUAGES.get(acc.language, acc.language)} "
        f"videos, posts at {acc.times(settings)}"
    )


def swap_accounts(first: str, second: str, settings: Settings | None = None) -> list[str]:
    """Fix two accounts set up the wrong way round (e.g. the Hindi channel saved as
    'telugu'). The folder names and languages stay; the Instagram accounts behind them
    (ID, @name, token, label, times) trade places. Every video goes on posting to the
    same real Instagram account as before, and waiting inbox files move with it.
    Returns what was done, line by line."""
    settings = settings or get_settings()
    a, b = _two_accounts(first, second, settings)
    _swap_saved(a, b, settings)
    moved_videos = _swap_videos(a.key, b.key)
    moved_files = _swap_inbox(a.key, b.key, settings)
    return [
        _now_line(a.key, settings),
        _now_line(b.key, settings),
        f"{moved_videos} video(s) keep posting to the same Instagram account as before.",
        f"{moved_files} waiting inbox file(s) moved to the matching folder.",
    ]


def load_account(settings: Settings | None = None) -> Account | None:
    """The default account (kept for older code and the single-account setup)."""
    return default_account(settings)


def _make_client(client_cls, token: str, settings: Settings, host: str):
    return client_cls(token, settings.instagram_api_version, host=host)


def _who_is_it(client, account_id: str) -> tuple[str, str]:
    """(Instagram user ID, @name) for this token."""
    if account_id:
        info = client.account_info(account_id)
        return str(info.get("id", account_id)), info.get("username", "")
    if client.uses_instagram_login:
        me = client.me()
        return str(me["user_id"]), me.get("username", "")
    found = client.find_instagram_accounts()
    if len(found) != 1:
        raise InstagramError(
            "Could not find the Instagram account ID automatically. Add "
            "AUTOREEL_INSTAGRAM_ACCOUNT_ID to .env, or give it with --ig-id "
            "(Meta Business settings -> Accounts -> Instagram accounts shows the ID)."
        )
    return str(found[0]["id"]), found[0].get("username", "")


def _token_and_id(token, account_id, existing, key, settings: Settings) -> tuple[str, str]:
    token = (token or (existing.access_token if existing and key else "") or "").strip()
    token = token or settings.instagram_access_token.strip()
    account_id = (account_id or "").strip()
    if not account_id and not key:
        account_id = settings.instagram_account_id.strip()
    if not token:
        raise InstagramError(
            "No token given. Put AUTOREEL_INSTAGRAM_ACCESS_TOKEN in .env or paste it."
        )
    return token, account_id


def connect(
    token: str | None = None,
    account_id: str | None = None,
    settings: Settings | None = None,
    client_cls=InstagramClient,
    key: str | None = None,
    label: str = "",
    language: str = "en",
    **options,
) -> Account:
    """Check the token with Instagram and remember the account.

    Without `key` this (re)connects the default account, as before.
    """
    settings = settings or get_settings()
    existing = get_account(key, settings) if key else default_account(settings)
    token, account_id = _token_and_id(token, account_id, existing, key, settings)
    host = settings.instagram_api_host
    client = _make_client(client_cls, token, settings, host)
    user_id, username = _who_is_it(client, account_id)

    if existing and (key is None or existing.key == key):
        base = existing
    else:
        base = Account(
            user_id, username, token, datetime.now(UTC), host,
            key=key or "english", label=label, language=language,
        )  # fmt: skip
    base.user_id, base.username, base.access_token = user_id, username, token
    base.saved_at, base.host = datetime.now(UTC), host
    if key:
        base.label = label or base.label
        base.language = language or base.language
    for name, value in options.items():
        if value not in (None, "") and hasattr(base, name):
            setattr(base, name, value)
    save_account(base, settings)
    return base


def get_client(
    settings: Settings | None = None, client_cls=InstagramClient, account: Account | None = None
):
    """Client for an account (the default one if none is given).

    Instagram-login tokens are refreshed when they are a week old.
    """
    settings = settings or get_settings()
    account = account or default_account(settings)
    if account is None:
        raise InstagramError("Instagram is not connected. Run: python -m autoreel.cli ig-connect")
    if account.is_youtube:
        raise InstagramError(f"'{account.key}' is a YouTube channel, not an Instagram account.")
    client = _make_client(client_cls, account.access_token, settings, account.host)
    if client.uses_instagram_login and datetime.now(UTC) - account.saved_at > REFRESH_AFTER:
        try:
            fresh = client.refresh_token()
            account.access_token = fresh["access_token"]
            account.saved_at = datetime.now(UTC)
            save_account(account, settings)
            client = _make_client(client_cls, account.access_token, settings, account.host)
        except (InstagramError, KeyError):
            pass  # the old token still works until it expires; try again next time
    return client, account


# ---------------------------------------------------------------- videos -> accounts
def set_video_account(video_id: str, key: str, settings: Settings | None = None) -> Account:
    from autoreel.database import session_scope
    from autoreel.models import VideoAccount

    account = get_account(key, settings)
    if account is None:
        raise InstagramError(f"No account called '{key}'. See: python -m autoreel.cli accounts")
    with session_scope() as session:
        row = session.get(VideoAccount, video_id) or VideoAccount(video_id=video_id)
        row.account_key = account.key
        session.merge(row)
    return account


def video_account_keys() -> dict[str, str]:
    """video_id -> account key, for videos that have one set."""
    from autoreel.database import session_scope
    from autoreel.models import VideoAccount

    with session_scope() as session:
        return {row.video_id: row.account_key for row in session.query(VideoAccount).all()}


def account_key_for_video(video_id: str, settings: Settings | None = None) -> str:
    accounts = list_accounts(settings)
    known = {a.key for a in accounts}
    key = video_account_keys().get(video_id)
    if key in known:
        return key
    return accounts[0].key if accounts else ""


def account_for_video(video_id: str, settings: Settings | None = None) -> Account | None:
    key = account_key_for_video(video_id, settings)
    return get_account(key, settings) if key else None


def account_for_post(post_id: str, settings: Settings | None = None) -> Account | None:
    from autoreel.database import session_scope
    from autoreel.models import ScheduledPost

    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        video_id = post.video_id if post else ""
    return account_for_video(video_id, settings) if video_id else default_account(settings)


def post_account_keys(settings: Settings | None = None) -> dict[str, str]:
    """video_id -> account key for every video (default account filled in)."""
    from autoreel.database import session_scope
    from autoreel.models import Video

    accounts = list_accounts(settings)
    known = {a.key for a in accounts}
    fallback = accounts[0].key if accounts else ""
    chosen = video_account_keys()
    with session_scope() as session:
        ids = [v.id for v in session.query(Video).all()]
    return {vid: (chosen.get(vid) if chosen.get(vid) in known else fallback) for vid in ids}


def speech_language(video_id: str, settings: Settings | None = None) -> str | None:
    """The spoken language to tell Whisper, if the video was given an account; else None
    (Whisper detects it by itself)."""
    key = video_account_keys().get(video_id)
    account = get_account(key, settings) if key else None
    return account.language if account else None


# ---------------------------------------------------------------- YouTube channels
def youtube_client(account: Account, settings: Settings | None = None, client_cls=None):
    """A YouTube client for a connected channel."""
    from autoreel.publish.youtube import YouTubeClient

    settings = settings or get_settings()
    cls = client_cls or YouTubeClient
    return cls(settings.youtube_client_id, settings.youtube_client_secret, account.access_token)


def connect_youtube(
    key: str,
    label: str = "",
    language: str = "en",
    settings: Settings | None = None,
    authorize=None,
    client_cls=None,
    **options,
) -> Account:
    """Sign in to a YouTube channel in the browser and remember it as an account."""
    from autoreel.publish.youtube import YouTubeClient, authorize_in_browser

    settings = settings or get_settings()
    key = (key or "").strip().lower()
    if not KEY_PATTERN.match(key):
        raise InstagramError(f"'{key}' can't be a channel name: use small letters, e.g. yt-telugu")
    existing = get_account(key, settings)
    if existing is not None and not existing.is_youtube:  # check before opening the browser
        raise InstagramError(f"'{key}' is already an Instagram account. Pick another name.")
    authorize = authorize or authorize_in_browser
    tokens = authorize(settings.youtube_client_id, settings.youtube_client_secret)
    cls = client_cls or YouTubeClient
    client = cls(
        settings.youtube_client_id, settings.youtube_client_secret, tokens["refresh_token"]
    )
    channel = client.my_channel()
    account = existing or Account(
        channel["id"],
        channel.get("handle") or channel.get("title", ""),
        tokens["refresh_token"],
        datetime.now(UTC),
        host="youtube",
        key=key,
        label=label,
        language=language,
        platform="youtube",
        publish_times=settings.youtube_publish_times,
        max_per_day=settings.youtube_max_per_day,
        per_series_per_day=1,
        clip_min_seconds=settings.youtube_clip_min_seconds,
        clip_preferred_seconds=settings.youtube_clip_preferred_seconds,
        clip_max_seconds=settings.youtube_clip_max_seconds,
        layout="original",
    )
    account.user_id = channel["id"]
    account.username = channel.get("handle") or channel.get("title", "")
    account.access_token = tokens["refresh_token"]
    account.saved_at = datetime.now(UTC)
    account.label = label or account.label
    account.language = language or account.language
    account.extra = {**account.extra, "channel_title": channel.get("title", "")}
    for name, value in options.items():
        if value not in (None, "", 0) and hasattr(account, name):
            setattr(account, name, value)
    save_account(account, settings)
    return account


def instagram_accounts(settings: Settings | None = None) -> list[Account]:
    return [a for a in list_accounts(settings) if not a.is_youtube]


def youtube_accounts(settings: Settings | None = None) -> list[Account]:
    return [a for a in list_accounts(settings) if a.is_youtube]
