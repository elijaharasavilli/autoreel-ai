"""At most N Reels a day on each channel, whatever happens.

The planner already spreads parts over the day, but late parts, retries and "post now" can
pile up on one day. So the limit is checked again right before every post, here on the laptop
and on the cloud server. Parts that don't fit get new times from tomorrow.
"""

from datetime import UTC, datetime, time, timedelta

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import PostStatus, RelayJob, ScheduledPost


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _today(now: datetime | None) -> tuple[datetime, datetime]:
    """Start and end of today on this computer's clock."""
    local = (now or datetime.now(UTC)).astimezone()
    start = datetime.combine(local.date(), time(0, 0)).astimezone()
    return start, datetime.combine(local.date() + timedelta(days=1), time(0, 0)).astimezone()


def _account_posts(session, account_key: str, statuses, settings: Settings) -> list[ScheduledPost]:
    from autoreel.publish.account import post_account_keys

    keys = post_account_keys(settings)
    rows = session.query(ScheduledPost).filter(ScheduledPost.status.in_(statuses)).all()
    return [p for p in rows if keys.get(p.video_id, account_key) == account_key]


def server_posts_today(
    account_key: str, settings: Settings | None = None, now: datetime | None = None
) -> set[str]:
    """Posts the cloud server will still post today (or is late with)."""
    from autoreel.relay.handover import is_on_server

    settings = settings or get_settings()
    _, end = _today(now)
    with session_scope() as session:
        return {
            p.id
            for p in _account_posts(session, account_key, [PostStatus.SCHEDULED], settings)
            if _utc(p.scheduled_at) < end and is_on_server(session, p.id)
        }


def posted_today(
    account_key: str, settings: Settings | None = None, now: datetime | None = None
) -> int:
    """Reels of this channel that went out today (or are going out right now)."""
    settings = settings or get_settings()
    start, end = _today(now)
    with session_scope() as session:
        posts = _account_posts(
            session, account_key, [PostStatus.PUBLISHED, PostStatus.PUBLISHING], settings
        )
        return sum(
            p.status == PostStatus.PUBLISHING
            or (p.published_at is not None and start <= _utc(p.published_at) < end)
            for p in posts
        )


def daily_limit(account_key: str, settings: Settings | None = None) -> int:
    from autoreel.publish.account import get_account

    settings = settings or get_settings()
    account = get_account(account_key, settings)
    if account is None:
        return min(settings.publish_max_per_day, settings.publish_hard_max_per_day)
    return account.daily_max(settings)


def room_today(
    account_key: str, settings: Settings | None = None, now: datetime | None = None
) -> int:
    """How many more Reels the laptop may post on this channel today."""
    settings = settings or get_settings()
    used = posted_today(account_key, settings, now)
    used += len(server_posts_today(account_key, settings, now))
    return max(daily_limit(account_key, settings) - used, 0)


def move_to_tomorrow(
    account_key: str, settings: Settings | None = None, now: datetime | None = None
) -> list[tuple[str, datetime]]:
    """The day is full: every waiting part of this channel gets a fresh time from tomorrow.

    Parts the server still posts today stay where they are, and failed parts are left alone.
    """
    from autoreel.publish.scheduler import rearrange_waiting

    settings = settings or get_settings()
    _, tomorrow = _today(now)
    return rearrange_waiting(
        start_day=tomorrow.date(),
        settings=settings,
        only_account=account_key,
        exclude=server_posts_today(account_key, settings, now),
        include_failed=False,
    )


def laptop_posts(settings: Settings | None = None, now: datetime | None = None) -> dict:
    """Channel -> times of the Reels this laptop posted lately, so the server counts them too."""
    from autoreel.publish.account import post_account_keys

    settings = settings or get_settings()
    since = (now or datetime.now(UTC)) - timedelta(hours=36)
    keys = post_account_keys(settings)
    found: dict[str, list[str]] = {}
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHED).all():
            if post.published_at is None or _utc(post.published_at) < since:
                continue
            row = session.get(RelayJob, post.id)
            if row is not None and row.remote_status == "published":
                continue  # the server posted this one: it knows
            key = keys.get(post.video_id)
            if key:
                found.setdefault(key, []).append(_utc(post.published_at).isoformat())
    return {key: sorted(times) for key, times in sorted(found.items())}
