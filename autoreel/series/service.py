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
