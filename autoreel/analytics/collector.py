"""Save snapshots of each published Reel's numbers."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import PostMetrics, PostStatus, ScheduledPost
from autoreel.publish.instagram import InstagramError, media_insights
from autoreel.publish.scheduler import as_utc

log = logging.getLogger(__name__)

FIELD_MAP = {
    "views": "views",
    "reach": "reach",
    "likes": "likes",
    "comments": "comments",
    "saved": "saved",
    "shares": "shares",
    "total_interactions": "total_interactions",
    "ig_reels_avg_watch_time": "avg_watch_ms",
    "ig_reels_video_view_total_time": "total_watch_ms",
}


@dataclass
class CollectResult:
    collected: int
    skipped: int
    failed: list[str]


def _last_collected(post_id: str) -> datetime | None:
    with session_scope() as session:
        row = (
            session.query(PostMetrics)
            .filter_by(post_id=post_id)
            .order_by(PostMetrics.collected_at.desc())
            .first()
        )
        return as_utc(row.collected_at) if row else None


def collect_metrics(
    client, force: bool = False, settings: Settings | None = None, account_key: str | None = None
) -> CollectResult:
    """Fetch numbers for every published Reel (of one account, if given), at most once per
    interval unless forced. Each account's Reels need that account's token."""
    settings = settings or get_settings()
    keys = {}
    if account_key is not None:
        from autoreel.publish.account import post_account_keys

        keys = post_account_keys(settings)
    interval = timedelta(hours=settings.analytics_interval_hours)
    now = datetime.now(UTC)
    with session_scope() as session:
        posts = [
            (p.id, p.media_id, p.title)
            for p in session.query(ScheduledPost)
            .filter(
                ScheduledPost.status == PostStatus.PUBLISHED, ScheduledPost.media_id.isnot(None)
            )
            .all()
            if account_key is None or keys.get(p.video_id, account_key) == account_key
        ]

    collected, skipped, failed = 0, 0, []
    for post_id, media_id, title in posts:
        last = _last_collected(post_id)
        if not force and last and now - last < interval:
            skipped += 1
            continue
        try:
            raw = media_insights(client, media_id)
        except InstagramError as exc:
            log.warning("Insights failed for %s: %s", title, exc)
            failed.append(f"{title}: {exc}")
            continue
        values = {FIELD_MAP[k]: v for k, v in raw.items() if k in FIELD_MAP}
        with session_scope() as session:
            session.add(PostMetrics(post_id=post_id, media_id=media_id, raw=raw, **values))
        collected += 1
    return CollectResult(collected, skipped, failed)
