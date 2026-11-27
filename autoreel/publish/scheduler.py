"""Choose posting times and add clips to the queue."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from autoreel.captions.service import get_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import Clip, ClipPlan, ClipStatus, PostStatus, Render, ScheduledPost

ACTIVE = (PostStatus.SCHEDULED, PostStatus.PUBLISHING, PostStatus.PUBLISHED)


class ScheduleError(Exception):
    pass


@dataclass
class ScheduleOutcome:
    clip_id: str
    title: str
    post_id: str | None
    when: datetime | None  # local time
    skipped_reason: str | None = None


def local_now() -> datetime:
    return datetime.now().astimezone()


def as_utc(value: datetime) -> datetime:
    """SQLite gives back times without a timezone; we always store UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def as_local(value: datetime) -> datetime:
    return as_utc(value).astimezone()


def parse_times(text: str) -> list[time]:
    times = []
    for part in text.split(","):
        part = part.strip()
        if part:
            hour, minute = part.split(":")
            times.append(time(int(hour), int(minute)))
    if not times:
        raise ScheduleError("AUTOREEL_PUBLISH_TIMES must list times like 10:00,18:00")
    return sorted(times)


def free_slots(
    start: datetime, times: list[time], max_per_day: int, taken: list[datetime]
) -> Iterator[datetime]:
    """Next posting times after `start`, at most max_per_day per day, skipping taken ones."""
    tz = start.tzinfo
    per_day = Counter(t.astimezone(tz).date() for t in taken)
    taken_set = {t.astimezone(tz).replace(second=0, microsecond=0) for t in taken}
    day: date = start.date()
    while True:
        for slot_time in times:
            slot = datetime.combine(day, slot_time, tzinfo=tz)
            if slot <= start or slot in taken_set or per_day[day] >= max_per_day:
                continue
            per_day[day] += 1
            taken_set.add(slot)
            yield slot
        day += timedelta(days=1)


def ready_clips(video_id: str) -> list[tuple[Clip, Render]]:
    """Approved clips of the latest plan that have a finished video and a caption."""
    with session_scope() as session:
        plan = (
            session.query(ClipPlan)
            .filter_by(video_id=video_id)
            .order_by(ClipPlan.created_at.desc())
            .first()
        )
        if plan is None:
            return []
        ready = []
        for clip in plan.clips:
            if clip.status != ClipStatus.APPROVED:
                continue
            render = (
                session.query(Render)
                .filter_by(clip_id=clip.id, status="done")
                .order_by(Render.created_at.desc())
                .first()
            )
            post = get_post(clip.id)
            has_caption = post is not None and bool(post.caption.strip())
            if render and Path(render.output_path).exists() and has_caption:
                ready.append((clip, render))
        session.expunge_all()
    order = {"sequential": 0, "highlight": 1}
    return sorted(
        ready, key=lambda cr: (order[cr[0].kind], cr[0].part_number or 0, cr[0].rank or 0)
    )


def schedule_clips(
    video_id: str,
    clip_ids: list[str] | None = None,
    start_at: datetime | None = None,
    settings: Settings | None = None,
) -> list[ScheduleOutcome]:
    settings = settings or get_settings()
    candidates = ready_clips(video_id)
    if clip_ids:
        candidates = [cr for cr in candidates if cr[0].id in clip_ids]
    if not candidates:
        raise ScheduleError(
            "No clips ready to post. A clip needs: approved + rendered + caption written."
        )

    with session_scope() as session:
        active = session.query(ScheduledPost).filter(ScheduledPost.status.in_(ACTIVE)).all()
        active_clip_ids = {p.clip_id for p in active}
        taken = [p.scheduled_at for p in active if p.status != PostStatus.PUBLISHED]
        taken += [
            p.published_at or p.scheduled_at for p in active if p.status == PostStatus.PUBLISHED
        ]

    times = parse_times(settings.publish_times)

    def slot_times() -> Iterator[datetime]:
        if start_at is not None:
            # A time you choose is used exactly (even if it is already past: posts at once).
            first = start_at.astimezone().replace(second=0, microsecond=0)
            yield first
            taken.append(first)
            yield from free_slots(first, times, settings.publish_max_per_day, taken)
        else:
            yield from free_slots(local_now(), times, settings.publish_max_per_day, taken)

    slots = slot_times()

    outcomes: list[ScheduleOutcome] = []
    for clip, render in candidates:
        if clip.id in active_clip_ids:
            outcomes.append(
                ScheduleOutcome(clip.id, clip.title, None, None, "already scheduled or posted")
            )
            continue
        if set(clip.overlaps or []) & active_clip_ids:
            outcomes.append(
                ScheduleOutcome(
                    clip.id,
                    clip.title,
                    None,
                    None,
                    "uses the same footage as a clip already scheduled or posted",
                )
            )
            continue
        when = next(slots)
        with session_scope() as session:
            post = ScheduledPost(
                clip_id=clip.id,
                video_id=clip.video_id,
                title=clip.title,
                scheduled_at=when.astimezone(UTC),
                video_path=render.output_path,
            )
            session.add(post)
            session.flush()
            post_id = post.id
        active_clip_ids.add(clip.id)
        outcomes.append(ScheduleOutcome(clip.id, clip.title, post_id, when))
    return outcomes


def list_queue(include_done: bool = True) -> list[ScheduledPost]:
    with session_scope() as session:
        query = session.query(ScheduledPost).order_by(ScheduledPost.scheduled_at)
        if not include_done:
            query = query.filter(
                ScheduledPost.status.in_([PostStatus.SCHEDULED, PostStatus.PUBLISHING])
            )
        posts = query.all()
        session.expunge_all()
    return posts


def cancel_post(post_id: str) -> None:
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        if post is None:
            raise ScheduleError(f"No scheduled post {post_id}")
        if post.status != PostStatus.SCHEDULED:
            raise ScheduleError(
                f"Only waiting posts can be cancelled (this one is {post.status.value})."
            )
        post.status = PostStatus.CANCELLED


def reschedule_post(post_id: str, when: datetime) -> None:
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        if post is None:
            raise ScheduleError(f"No scheduled post {post_id}")
        if post.status not in (PostStatus.SCHEDULED, PostStatus.FAILED, PostStatus.CANCELLED):
            raise ScheduleError(f"This post is {post.status.value} and cannot be moved.")
        post.scheduled_at = when.astimezone(UTC)
        post.status = PostStatus.SCHEDULED
        post.last_error = None
