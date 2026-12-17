"""Create and read series. A series name is shown on every part:
"Sand Falling • Part 3" on the cover, in the video, in the caption and as #SandFalling.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from autoreel.database import session_scope
from autoreel.models import Clip, Series

PALETTE = ["#FF7A00", "#1E88E5", "#7C3AED", "#16A34A", "#E11D48", "#0EA5A4", "#F59E0B"]


@dataclass
class SeriesInfo:
    name: str
    hashtag: str
    color: str


def hashtag_for(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name)
    return "".join(w[:1].upper() + w[1:] for w in words)[:60] or "StorySeries"


def name_from_filename(path: str | Path) -> str | None:
    """'Sand Falling.mp4' -> 'Sand Falling'. Random camera/WhatsApp names give None."""
    stem = re.sub(r"[_\-.]+", " ", Path(path).stem).strip()
    letters = sum(ch.isalpha() for ch in stem)
    digits = sum(ch.isdigit() for ch in stem)
    if letters < 3 or digits > letters:
        return None
    return " ".join(w[:1].upper() + w[1:] for w in stem.split())[:80]


def set_series(video_id: str, name: str) -> SeriesInfo:
    name = " ".join(name.split())[:80]
    if not name:
        raise ValueError("The series name is empty.")
    with session_scope() as session:
        series = session.query(Series).filter_by(video_id=video_id).first()
        if series is None:
            color = PALETTE[session.query(Series).count() % len(PALETTE)]
            series = Series(video_id=video_id, name=name, hashtag=hashtag_for(name), color=color)
            session.add(series)
        else:
            series.name, series.hashtag = name, hashtag_for(name)
        return SeriesInfo(series.name, series.hashtag, series.color)


def get_series(video_id: str) -> SeriesInfo | None:
    with session_scope() as session:
        series = session.query(Series).filter_by(video_id=video_id).first()
        return SeriesInfo(series.name, series.hashtag, series.color) if series else None


def series_label(clip: Clip) -> str | None:
    """'Sand Falling • Part 3' for a part of a series, otherwise None."""
    if clip.kind != "sequential" or not clip.part_number:
        return None
    series = get_series(clip.video_id)
    return f"{series.name} \u2022 Part {clip.part_number}" if series else None


# ------------------------------------------------------------ series in several videos
# A long story often arrives as several files ("Love Ki Century" part one, then part two).
# Videos with the same series name on the same account form one chain: the numbering goes
# on (Part 6, 7... after Part 5 of the earlier video) and parts are posted in that order.


def _same_name(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def series_chain(video_id: str) -> list[str]:
    """Video IDs of this video's series chain, oldest first (just [video_id] if alone)."""
    from autoreel.models import Video
    from autoreel.publish.account import post_account_keys

    with session_scope() as session:
        mine = session.query(Series).filter_by(video_id=video_id).first()
        if mine is None:
            return [video_id]
        wanted = _same_name(mine.name)
        rows = [
            (s.video_id, s.created_at)
            for s in session.query(Series).all()
            if _same_name(s.name) == wanted and session.get(Video, s.video_id) is not None
        ]
    if len(rows) < 2:
        return [video_id]
    keys = post_account_keys()
    account = keys.get(video_id, "")
    rows = [r for r in rows if keys.get(r[0], "") == account]
    rows.sort(key=lambda r: (r[1], r[0]))
    return [vid for vid, _ in rows] or [video_id]


def latest_plan_id(session, video_id: str) -> str | None:
    from autoreel.models import ClipPlan

    plan = (
        session.query(ClipPlan)
        .filter_by(video_id=video_id)
        .order_by(ClipPlan.created_at.desc())
        .first()
    )
    return plan.id if plan else None


def chain_plan_ids(session, clip: Clip) -> list[str]:
    """The clip's own plan plus the newest plan of every other video in its chain."""
    ids = [clip.plan_id]
    for vid in series_chain(clip.video_id):
        if vid != clip.video_id:
            plan_id = latest_plan_id(session, vid)
            if plan_id:
                ids.append(plan_id)
    return ids


def part_offset(video_id: str) -> int:
    """How many parts earlier videos of the chain already have (0 for a new series)."""
    chain = series_chain(video_id)
    earlier = chain[: chain.index(video_id)] if video_id in chain else []
    best = 0
    with session_scope() as session:
        for vid in earlier:
            plan_id = latest_plan_id(session, vid)
            if plan_id is None:
                continue
            numbers = [
                c.part_number or 0
                for c in session.query(Clip).filter_by(plan_id=plan_id, kind="sequential").all()
            ]
            best = max([best, *numbers])
    return best


def chain_total_parts(session, clip: Clip) -> int:
    """The highest part number of the clip's plan (so Part 7 of 9 counts right)."""
    numbers = [
        c.part_number or 0
        for c in session.query(Clip).filter_by(plan_id=clip.plan_id, kind="sequential").all()
    ]
    return max(numbers, default=0)


def previous_chain_clip(session, clip: Clip) -> Clip | None:
    """Part N-1 of the same series: in this video, or the last part of the earlier video."""
    if clip.kind != "sequential" or not clip.part_number or clip.part_number < 2:
        return None
    return (
        session.query(Clip)
        .filter(
            Clip.plan_id.in_(chain_plan_ids(session, clip)),
            Clip.kind == "sequential",
            Clip.part_number == clip.part_number - 1,
        )
        .first()
    )


def chain_name_suggestions(account_key: str, limit: int = 4) -> list[str]:
    """Newest series names of one account (for the Telegram 'name this video' buttons)."""
    from autoreel.publish.account import post_account_keys

    keys = post_account_keys()
    with session_scope() as session:
        rows = sorted(session.query(Series).all(), key=lambda s: s.created_at, reverse=True)
        names, seen = [], set()
        for s in rows:
            if account_key and keys.get(s.video_id, "") != account_key:
                continue
            if _same_name(s.name) in seen:
                continue
            seen.add(_same_name(s.name))
            names.append(s.name)
            if len(names) >= limit:
                break
    return names


def parts_so_far(name: str, account_key: str) -> int:
    """Highest part number a series name already has on one account (0 = a new series)."""
    from autoreel.publish.account import post_account_keys

    wanted = _same_name(name)
    keys = post_account_keys()
    best = 0
    with session_scope() as session:
        for s in session.query(Series).all():
            if _same_name(s.name) != wanted or keys.get(s.video_id, "") != account_key:
                continue
            plan_id = latest_plan_id(session, s.video_id)
            if plan_id is None:
                continue
            numbers = [
                c.part_number or 0
                for c in session.query(Clip).filter_by(plan_id=plan_id, kind="sequential").all()
            ]
            best = max([best, *numbers])
    return best
