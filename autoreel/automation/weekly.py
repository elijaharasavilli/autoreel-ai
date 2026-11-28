"""The weekly report: what happened, how it went, and what comes next."""

import shutil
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


def build_weekly_text(now: datetime | None = None, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    now = (now or datetime.now(UTC)).astimezone(UTC)
    week_ago = now - timedelta(days=7)
    next_week = now + timedelta(days=7)
    lines = [
        "AutoReel weekly report",
        f"{as_local(week_ago):%d %b} - {as_local(now):%d %b %Y}",
        "",
    ]

    with session_scope() as session:
        posts = session.query(ScheduledPost).all()
        published = [
            p
            for p in posts
            if p.status == PostStatus.PUBLISHED
            and p.published_at
            and as_utc(p.published_at) >= week_ago
        ]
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
            v
            for v in session.query(Video).all()
            if v.created_at and as_utc(v.created_at) >= week_ago
        ]
        published_rows = [(p, _latest_views(session, p.id)) for p in published]
        upcoming_rows = [(p.title, as_local(p.scheduled_at)) for p in upcoming]
        failed_rows = [(p.title, p.last_error or "") for p in failed]
        new_video_names = [v.original_filename for v in new_videos]

    lines.append(f"Posted this week: {len(published_rows)}")
    total_views = sum(v or 0 for _, v in published_rows)
    for post, views in sorted(published_rows, key=lambda r: -(r[1] or 0)):
        views_text = f"{views} views" if views is not None else "no numbers yet"
        lines.append(f"- {post.title} ({views_text})")
        if post.permalink:
            lines.append(f"  {post.permalink}")
    if published_rows:
        lines.append(f"Total views of this week's Reels: {total_views}")
    lines.append("")

    lines.append(f"Coming up (next 7 days): {len(upcoming_rows)}")
    for title, when in upcoming_rows:
        lines.append(f"- {when:%a %d %b %H:%M}  {title}")
    if not upcoming_rows:
        lines.append("- Nothing scheduled. Drop a new video in the inbox folder.")
    lines.append("")

    if new_video_names:
        lines.append(f"New videos added: {', '.join(new_video_names)}")
    if failed_rows:
        lines.append("Problems:")
        for title, error in failed_rows:
            lines.append(f"- {title}: {error[:150]}")
    if new_video_names or failed_rows:
        lines.append("")

    report = build_report()
    if report.advice:
        lines.append("Suggestions:")
        for advice in report.advice:
            lines.append(
                f"- {advice.title}: {advice.detail} ({advice.strength}, {advice.based_on} posts)"
            )
    else:
        for note in report.notes:
            lines.append(f"Note: {note}")
    lines.append("")

    from autoreel.analytics.learning import MIN_POSTS, learn

    lessons = learn()
    if lessons.ready:
        lines.append(f"What AutoReel learned (from {lessons.based_on} Reels):")
        lines += [f"- {insight}" for insight in lessons.insights] or ["- No clear patterns yet."]
        lines.append("- Your top captions are now used as examples for new captions.")
    else:
        lines.append(
            f"Learning: {lessons.based_on}/{MIN_POSTS} Reels with numbers so far; "
            "caption learning starts after that."
        )
    lines.append("")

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
