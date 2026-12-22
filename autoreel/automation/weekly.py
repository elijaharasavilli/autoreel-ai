"""The weekly report: what happened, how it went, and what comes next."""

import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.analytics.report import build_report
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import PostMetrics, PostStatus, ScheduledPost, Video
from autoreel.publish.scheduler import as_local, as_utc


def _latest_views(session, post_id: str) -> int | None:
    snap = (
        session.query(PostMetrics)
        .filter_by(post_id=post_id)
        .order_by(PostMetrics.collected_at.desc())
        .first()
    )
    return snap.views if snap else None


@dataclass
class _Week:
    published: list  # (post, views or None)
    upcoming: list  # (title, local time)
    failed: list  # (title, error)
    new_videos: list  # file names


def _this_week(now: datetime) -> _Week:
    week_ago, next_week = now - timedelta(days=7), now + timedelta(days=7)
    with session_scope() as session:
        posts = session.query(ScheduledPost).all()
        published = [
            p for p in posts
            if p.status == PostStatus.PUBLISHED and p.published_at
            and as_utc(p.published_at) >= week_ago
        ]  # fmt: skip
        failed = [
            p for p in posts if p.status == PostStatus.FAILED and as_utc(p.scheduled_at) >= week_ago
        ]
        upcoming = sorted(
            (
                p
                for p in posts
                if p.status == PostStatus.SCHEDULED and as_utc(p.scheduled_at) <= next_week
            ),
            key=lambda p: as_utc(p.scheduled_at),
        )
        new_videos = [
            v.original_filename
            for v in session.query(Video).all()
            if v.created_at and as_utc(v.created_at) >= week_ago
        ]
        return _Week(
            [(p, _latest_views(session, p.id)) for p in published],
            [(p.title, as_local(p.scheduled_at)) for p in upcoming],
            [(p.title, p.last_error or "") for p in failed],
            new_videos,
        )


def _posted_lines(rows: list) -> list[str]:
    lines = [f"Posted this week: {len(rows)}"]
    for post, views in sorted(rows, key=lambda r: -(r[1] or 0)):
        views_text = f"{views} views" if views is not None else "no numbers yet"
        lines.append(f"- {post.title} ({views_text})")
        if post.permalink:
            lines.append(f"  {post.permalink}")
    if rows:
        lines.append(f"Total views of this week's Reels: {sum(v or 0 for _, v in rows)}")
    return lines + [""]


def _upcoming_lines(rows: list) -> list[str]:
    lines = [f"Coming up (next 7 days): {len(rows)}"]
    lines += [f"- {when:%a %d %b %H:%M}  {title}" for title, when in rows]
    if not rows:
        lines.append("- Nothing scheduled. Drop a new video in the inbox folder.")
    return lines + [""]


def _news_lines(week: _Week) -> list[str]:
    lines = []
    if week.new_videos:
        lines.append(f"New videos added: {', '.join(week.new_videos)}")
    if week.failed:
        lines.append("Problems:")
        lines += [f"- {title}: {error[:150]}" for title, error in week.failed]
    return lines + [""] if lines else []


def _advice_lines() -> list[str]:
    report = build_report()
    if not report.advice:
        return [f"Note: {note}" for note in report.notes] + [""]
    lines = ["Suggestions:"]
    for advice in report.advice:
        lines.append(
            f"- {advice.title}: {advice.detail} ({advice.strength}, {advice.based_on} posts)"
        )
    return lines + [""]


def _learning_lines() -> list[str]:
    from autoreel.analytics.learning import MIN_POSTS, learn

    lessons = learn()
    if not lessons.ready:
        return [
            f"Learning: {lessons.based_on}/{MIN_POSTS} Reels with numbers so far; "
            "caption learning starts after that.",
            "",
        ]
    return [
        f"What AutoReel learned (from {lessons.based_on} Reels):",
        *([f"- {insight}" for insight in lessons.insights] or ["- No clear patterns yet."]),
        "- Your top captions are now used as examples for new captions.",
        "",
    ]


def build_weekly_text(now: datetime | None = None, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    now = (now or datetime.now(UTC)).astimezone(UTC)
    week = _this_week(now)
    lines = [
        "AutoReel weekly report",
        f"{as_local(now - timedelta(days=7)):%d %b} - {as_local(now):%d %b %Y}",
        "",
        *_posted_lines(week.published),
        *_upcoming_lines(week.upcoming),
        *_news_lines(week),
        *_advice_lines(),
        *_learning_lines(),
    ]
    free_gb = shutil.disk_usage(settings.data_dir).free / 1024**3
    lines.append(
        f"Free disk space: {free_gb:.0f} GB"
        + ("  (low! delete old videos)" if free_gb < 15 else "")
    )
    return "\n".join(lines)


def save_weekly_report(text: str, settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    settings.ensure_dirs()
    path = settings.reports_dir / f"weekly_{datetime.now():%Y-%m-%d}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def latest_weekly_report(settings: Settings | None = None) -> tuple[Path, str] | None:
    settings = settings or get_settings()
    if not settings.reports_dir.exists():
        return None
    files = sorted(settings.reports_dir.glob("weekly_*.txt"))
    if not files:
        return None
    return files[-1], files[-1].read_text(encoding="utf-8")
