"""Connect an Instagram account and keep its access token fresh.

The token is saved in data/secrets/instagram.json (data/ is never committed).
Long-lived Instagram tokens last 60 days; we refresh them automatically.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from autoreel.config import Settings, get_settings
from autoreel.publish.instagram import InstagramClient, InstagramError

REFRESH_AFTER = timedelta(days=7)


@dataclass
class Account:
    user_id: str
    username: str
    access_token: str
    saved_at: datetime


def _store(settings: Settings):
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    return settings.secrets_dir / "instagram.json"


def save_account(account: Account, settings: Settings | None = None) -> None:
    path = _store(settings or get_settings())
    path.write_text(
        json.dumps(
            {
                "user_id": account.user_id,
                "username": account.username,
                "access_token": account.access_token,
                "saved_at": account.saved_at.isoformat(),
            }
        ),
        encoding="utf-8",
    )


def load_account(settings: Settings | None = None) -> Account | None:
    path = _store(settings or get_settings())
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return Account(
        data["user_id"],
        data["username"],
        data["access_token"],
        datetime.fromisoformat(data["saved_at"]),
    )


def connect(token: str | None = None, settings: Settings | None = None, client_cls=InstagramClient):
    """Check the token with Instagram and remember the account."""
    settings = settings or get_settings()
    token = (token or settings.instagram_access_token).strip()
    if not token:
        raise InstagramError(
            "No token given. Put AUTOREEL_INSTAGRAM_ACCESS_TOKEN in .env or paste it."
        )
    client = client_cls(token, settings.instagram_api_version)
    me = client.me()
    account = Account(str(me["user_id"]), me.get("username", ""), token, datetime.now(UTC))
    save_account(account, settings)
    return account


def get_client(settings: Settings | None = None, client_cls=InstagramClient):
    """Client for the saved account, refreshing the token when it is a week old."""
    settings = settings or get_settings()
    account = load_account(settings)
    if account is None:
        raise InstagramError("Instagram is not connected. Run: python -m autoreel.cli ig-connect")
    client = client_cls(account.access_token, settings.instagram_api_version)
    if datetime.now(UTC) - account.saved_at > REFRESH_AFTER:
        try:
            fresh = client.refresh_token()
            account.access_token = fresh["access_token"]
            account.saved_at = datetime.now(UTC)
            save_account(account, settings)
            client = client_cls(account.access_token, settings.instagram_api_version)
        except (InstagramError, KeyError):
            pass  # the old token still works until it expires; try again next time
    return client, account
