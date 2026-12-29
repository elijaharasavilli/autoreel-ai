"""Choose posting times and add clips to the queue."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from autoreel.captions.service import get_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import Clip, ClipPlan, ClipStatus, PostStatus, Render, ScheduledPost, Series
from autoreel.series.service import series_chain, series_label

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
    start: datetime,
    times: list[time],
    max_per_day: int,
    taken: list[datetime],
    own_taken: list[datetime] | None = None,
    own_max_per_day: int | None = None,
) -> Iterator[datetime]:
    """Next posting times after `start`.

    max_per_day limits all posts per day; own_max_per_day limits this series per day.
    """
    tz = start.tzinfo
    per_day = Counter(t.astimezone(tz).date() for t in taken)
    own_per_day = Counter(t.astimezone(tz).date() for t in (own_taken or []))
    own_max = own_max_per_day if own_max_per_day is not None else max_per_day
    taken_set = {t.astimezone(tz).replace(second=0, microsecond=0) for t in taken}
    day: date = start.date()
    while True:
        for slot_time in times:
            slot = datetime.combine(day, slot_time, tzinfo=tz)
            if (
                slot <= start
                or slot in taken_set
                or per_day[day] >= max_per_day
                or own_per_day[day] >= own_max
            ):
                continue
            per_day[day] += 1
            own_per_day[day] += 1
            taken_set.add(slot)
            yield slot
        day += timedelta(days=1)


def account_limits(video_id: str, settings: Settings) -> tuple[str, list[time], int, int]:
    """(account key, posting times, max posts a day, max per series a day) for a video.

    Every Instagram account has its own times and its own daily limit.
    """
    from autoreel.publish.account import account_for_video

    account = account_for_video(video_id, settings)
    if account is None:
        return (
            "",
            parse_times(settings.publish_times),
            min(settings.publish_max_per_day, settings.publish_hard_max_per_day),
            settings.publish_per_series_per_day,
        )
    return (
        account.key,
        parse_times(account.times(settings)),
        account.daily_max(settings),
        account.series_daily_max(settings),
    )


def series_times(video_id: str, settings: Settings) -> tuple[list[time], int]:
    """Each series gets its own posting times so series take turns (A, B, A, B).

    With times 10:00, 13:00, 18:00, 21:00 and 2 posts per series:
    first series -> 10:00 and 18:00, second series -> 13:00 and 21:00.
    Only series of the same Instagram account share (and split) its times.
    """
    from autoreel.publish.account import post_account_keys

    key, times, daily_max, per_series_max = account_limits(video_id, settings)
    with session_scope() as session:
        if session.query(Series).filter_by(video_id=video_id).first() is None:
            return times, daily_max
        busy = {
            p.video_id
            for p in session.query(ScheduledPost)
            .filter(ScheduledPost.status.in_([PostStatus.SCHEDULED, PostStatus.PUBLISHING]))
            .all()
        }
        keys = post_account_keys(settings)
        active = sorted(
            (
                s
                for s in session.query(Series).all()
                if (s.video_id in busy or s.video_id == video_id)
                and keys.get(s.video_id, key) == key
            ),
            key=lambda s: as_utc(s.created_at),
        )
    # Videos of one series chain (same name, same account) share one lane.
    lanes_in_order: list[str] = []
    for s in active:
        root = series_chain(s.video_id)[0]
        if root not in lanes_in_order:
            lanes_in_order.append(root)
    lane = lanes_in_order.index(series_chain(video_id)[0])
    active = lanes_in_order
    per_series = max(1, per_series_max)
    lanes = max(len(active), max(1, len(times) // per_series))
    lane_times = [t for i, t in enumerate(times) if i % lanes == lane % lanes]
    return (lane_times or times), per_series


def ready_clips(video_id: str) -> list[tuple[Clip, Render | None]]:
    """Approved clips of the latest plan with a caption. Rendering may happen later:
    parts are rendered shortly before they are posted, to save disk space."""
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
            post = get_post(clip.id)
            if post is None or not post.caption.strip():
                continue
            render = (
                session.query(Render)
                .filter_by(clip_id=clip.id, status="done")
                .order_by(Render.created_at.desc())
                .first()
            )
            if render and not Path(render.output_path).exists():
                render = None
            ready.append((clip, render))
        session.expunge_all()
    order = {"sequential": 0, "highlight": 1}
    return sorted(
        ready, key=lambda cr: (order[cr[0].kind], cr[0].part_number or 0, cr[0].rank or 0)
    )


@dataclass
class _Busy:
    """Times already used, so new parts go to free times."""

    clip_ids: set  # clips already scheduled or posted
    taken: list  # times used by this Instagram account
    own_taken: list  # times used by this series
    not_before: datetime | None  # the earlier video of the series ends here


def _busy_times(video_id: str, settings: Settings) -> tuple[_Busy, int]:
    """(_Busy, the account's daily maximum)."""
    from autoreel.publish.account import post_account_keys

    with session_scope() as session:
        active = session.query(ScheduledPost).filter(ScheduledPost.status.in_(ACTIVE)).all()

        def when(p):
            return as_utc(p.published_at or p.scheduled_at)

        keys = post_account_keys(settings)
        key, _times, daily_max, _ = account_limits(video_id, settings)
        chain = set(series_chain(video_id))
        # A later video of a series starts after the earlier video's last part.
        earlier = [
            as_utc(p.scheduled_at)
            for p in active
            if p.video_id in chain and p.video_id != video_id and p.status != PostStatus.PUBLISHED
        ]
        busy = _Busy(
            clip_ids={p.clip_id for p in active},
            taken=[when(p) for p in active if keys.get(p.video_id, key) == key],
            own_taken=[when(p) for p in active if p.video_id in chain],
            not_before=max(earlier, default=None),
        )
    return busy, daily_max


def _slot_times(video_id, busy: _Busy, daily_max, start_at, settings) -> Iterator[datetime]:
    times, own_max = series_times(video_id, settings)
    if start_at is not None:
        # A time you choose is used exactly (even if it is already past: posts at once).
        first = start_at.astimezone().replace(second=0, microsecond=0)
        yield first
        busy.taken.append(first)
        busy.own_taken.append(first)
        yield from free_slots(first, times, daily_max, busy.taken, busy.own_taken, own_max)
        return
    start = local_now()
    if busy.not_before is not None and as_local(busy.not_before) > start:
        start = as_local(busy.not_before)
    yield from free_slots(start, times, daily_max, busy.taken, busy.own_taken, own_max)


def _skip_reason(clip, busy_clip_ids: set) -> str | None:
    if clip.id in busy_clip_ids:
        return "already scheduled or posted"
    if set(clip.overlaps or []) & busy_clip_ids:
        return "uses the same footage as a clip already scheduled or posted"
    return None


def _add_post(clip, title: str, slot: datetime, render) -> str:
    with session_scope() as session:
        post = ScheduledPost(
            clip_id=clip.id,
            video_id=clip.video_id,
            title=title,
            scheduled_at=slot.astimezone(UTC),
            video_path=render.output_path if render else "",
        )
        session.add(post)
        session.flush()
        return post.id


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
        raise ScheduleError("No clips ready to post. A clip needs: approved + caption written.")
    busy, daily_max = _busy_times(video_id, settings)
    slots = _slot_times(video_id, busy, daily_max, start_at, settings)
    outcomes: list[ScheduleOutcome] = []
    for clip, render in candidates:
        title = series_label(clip) or clip.title
        why = _skip_reason(clip, busy.clip_ids)
        if why:
            outcomes.append(ScheduleOutcome(clip.id, title, None, None, why))
            continue
        slot = next(slots)
        post_id = _add_post(clip, title, slot, render)
        busy.clip_ids.add(clip.id)
        outcomes.append(ScheduleOutcome(clip.id, title, post_id, slot))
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


def _simple(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _day_is_full(video_id: str) -> str | None:
    """Why this video's channel can't post any more today, or None."""
    from autoreel.publish.account import account_for_video
    from autoreel.publish.limits import posted_today

    account = account_for_video(video_id)
    if account is None:
        return None
    limit = account.daily_max(get_settings())
    if posted_today(account.key) < limit:
        return None
    return f"{account.name} already posted {limit} today, which is its limit. Next one: tomorrow."


def post_next_now(name: str = "") -> tuple[ScheduledPost | None, str]:
    """Move the next waiting part (of the named series, if given) to 'now'.

    Only that one post moves; every other post keeps its usual time.
    Returns (post, message). Parts always stay in order, so it is always
    the earliest part of a series that is posted.
    """
    wanted = _simple(name)
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED)
            .order_by(ScheduledPost.scheduled_at)
            .all()
        )
        if wanted:
            posts = [p for p in posts if wanted in _simple(p.title)]
        if not posts:
            hint = f" matching '{name}'" if name else ""
            return None, f"No waiting posts{hint}. Send /queue to see what is scheduled."
        post = posts[0]
        planned = as_local(post.scheduled_at)
        now = datetime.now(UTC)
        if as_utc(post.scheduled_at) <= now:
            return post, f"{post.title} is already due and will post within a minute."
        full = _day_is_full(post.video_id)
        if full:
            return None, full
        post.scheduled_at = now
        post.last_error = f"Posted early on request (was {planned:%a %d %b %H:%M})"
        session.flush()
        session.expunge(post)
    return post, (
        f"OK! {post.title} (planned {planned:%a %d %b %H:%M}) will start posting within a minute "
        "(rendering can add a few minutes).\n"
        "Everything else keeps its usual time."
    )


def _waiting_parts(
    only_account: str | None = None, exclude: set | None = None, include_failed: bool = True
) -> list:
    """Every waiting part as (series root video, part number, post id).

    Videos of one series share the root, so they stay together and in order.
    """
    from autoreel.publish.account import account_key_for_video

    found = []
    wanted = [PostStatus.SCHEDULED] + ([PostStatus.FAILED] if include_failed else [])
    with session_scope() as session:
        waiting = session.query(ScheduledPost).filter(ScheduledPost.status.in_(wanted)).all()
        for post in waiting:
            if only_account is not None and account_key_for_video(post.video_id) != only_account:
                continue
            if exclude and post.id in exclude:
                continue
            clip = session.get(Clip, post.clip_id)
            part = (clip.part_number or 0) if clip else 0
            found.append((series_chain(post.video_id)[0], part, post.id))
    return found


def _series_order() -> dict:
    """Video ID -> when its series was made (older stories go first)."""
    with session_scope() as session:
        return {s.video_id: as_utc(s.created_at) for s in session.query(Series).all()}


def _oldest_first(order: dict):
    return lambda video_id: order.get(video_id, datetime.max.replace(tzinfo=UTC))


def _set_time(session, post_id: str, when: datetime) -> ScheduledPost:
    """Waiting again at this time, with a fresh count of tries."""
    post = session.get(ScheduledPost, post_id)
    post.scheduled_at = when.astimezone(UTC)
    post.status = PostStatus.SCHEDULED
    post.attempts = 0
    post.last_error = None
    return post


def _used_times(settings: Settings, exclude: set | None) -> tuple[dict, dict]:
    """Times already used: ({account: [times]}, {series root: [times]}).

    These are posts that are out, and the ones in `exclude` (they keep their time).
    """
    from autoreel.publish.account import account_key_for_video

    recent = local_now() - timedelta(days=2)
    with session_scope() as session:
        used = [
            (p.video_id, as_utc(p.published_at or p.scheduled_at))
            for p in session.query(ScheduledPost).filter(ScheduledPost.status.in_(ACTIVE)).all()
            if p.status != PostStatus.SCHEDULED or p.id in (exclude or ())
        ]
    by_account: dict[str, list[datetime]] = {}
    by_series: dict[str, list[datetime]] = {}
    for video_id, when in used:
        if when < recent:
            continue
        by_account.setdefault(account_key_for_video(video_id, settings), []).append(when)
        by_series.setdefault(series_chain(video_id)[0], []).append(when)
    return by_account, by_series


def rearrange_waiting(
    start_day: date | None = None,
    settings: Settings | None = None,
    start_at: datetime | None = None,
    only_account: str | None = None,
    exclude: set[str] | None = None,
    include_failed: bool = True,
):
    """Give every waiting part fresh times from `start_day` (default: tomorrow).

    `start_at` starts at that exact moment instead (e.g. now), and `only_account`
    moves the parts of one channel only (other channels keep their times).
    Posts in `exclude` keep their time.

    Each series keeps its own evening times and its parts stay in order, so with
    two series a day looks like: A part 3, B part 3, A part 4, B part 4.
    Published posts and drafts are not touched. Returns [(title, new time)].
    """
    settings = settings or get_settings()
    tz = local_now().tzinfo
    start_day = start_day or (local_now().date() + timedelta(days=1))
    start = datetime.combine(start_day, time(0, 0), tzinfo=tz) - timedelta(minutes=1)
    if start_at is not None:
        start = start_at.astimezone(tz)
    by_video: dict[str, list[tuple[int, str]]] = {}
    for root, part, post_id in _waiting_parts(only_account, exclude, include_failed):
        by_video.setdefault(root, []).append((part, post_id))
    videos = sorted(by_video, key=_oldest_first(_series_order()))

    taken, own_used = _used_times(settings, exclude)  # what is posted already counts too
    plan: list[tuple[str, datetime]] = []
    for video_id in videos:
        key, _times, daily_max, _ = account_limits(video_id, settings)
        times, own_max = series_times(video_id, settings)
        own = own_used.setdefault(video_id, [])
        account_taken = taken.setdefault(key, [])
        slots = free_slots(start, times, daily_max, account_taken, own, own_max)
        for _, post_id in sorted(by_video[video_id]):
            slot = next(slots)
            account_taken.append(slot)
            own.append(slot)
            plan.append((post_id, slot))

    with session_scope() as session:
        results = [(_set_time(session, post_id, slot).title, slot) for post_id, slot in plan]
    return sorted(results, key=lambda r: r[1])


def _queue_approved(account_key: str, settings: Settings) -> list[str]:
    """Queue every approved part of this channel's stories. Returns the new titles."""
    from autoreel.publish.account import account_key_for_video

    order = _series_order()
    queued: list[str] = []
    for video_id in sorted(order, key=lambda v: order[v]):
        if account_key_for_video(video_id) != account_key:
            continue
        try:
            outcomes = schedule_clips(video_id, settings=settings)
        except ScheduleError:
            continue  # nothing approved and waiting to be queued
        queued += [o.title for o in outcomes if o.post_id]
    return queued


def _next_parts_today(account_key, first_today: time, gap_minutes, now_local) -> set[str]:
    """Move the next part of each story to today, gap_minutes apart. Returns their post IDs."""
    firsts: dict[str, tuple[int, str]] = {}
    for root, part, post_id in _waiting_parts(account_key):
        if root not in firsts or part < firsts[root][0]:
            firsts[root] = (part, post_id)
    tz = now_local.tzinfo
    first = datetime.combine(now_local.date(), first_today, tzinfo=tz)
    if first < now_local + timedelta(minutes=5):
        first = (now_local + timedelta(minutes=10)).replace(second=0, microsecond=0)
    roots = sorted(firsts, key=_oldest_first(_series_order()))
    with session_scope() as session:
        for i, root in enumerate(roots):
            _set_time(session, firsts[root][1], first + timedelta(minutes=gap_minutes * i))
    return {post_id for _, post_id in firsts.values()}


def daily_plan(
    account_key: str,
    first_today: time | None = None,
    gap_minutes: int = 30,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> tuple[list[str], list[tuple[str, datetime]]]:
    """Plan one channel: queue its approved story parts, then give every waiting part
    fresh times. With `first_today`, the next part of each story posts today (stories
    `gap_minutes` apart, from that time) and the rest follow from tomorrow.
    The daily limit per story comes from the channel's settings (account-limits).
    Returns (titles newly queued, [(title, time)]).
    """
    settings = settings or get_settings()
    tz = local_now().tzinfo
    now_local = (now or datetime.now(UTC)).astimezone(tz)
    queued = _queue_approved(account_key, settings)
    exclude: set[str] = set()
    if first_today is not None:
        exclude = _next_parts_today(account_key, first_today, gap_minutes, now_local)
    if exclude:
        rest = rearrange_waiting(
            start_day=now_local.date() + timedelta(days=1),
            settings=settings,
            only_account=account_key,
            exclude=exclude,
        )
    else:
        rest = rearrange_waiting(settings=settings, start_at=now_local, only_account=account_key)
    with session_scope() as session:
        today = [
            (p.title, as_utc(p.scheduled_at).astimezone(tz))
            for p in (session.get(ScheduledPost, i) for i in exclude)
            if p is not None
        ]
    return queued, sorted(today + rest, key=lambda r: r[1])
