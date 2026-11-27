"""Turn collected numbers into a table and honest, explainable advice.

Small accounts have few posts, so every suggestion says how many posts it is
based on. With fewer than MIN_POSTS posts we only describe, we do not advise.
"""

from dataclasses import dataclass, field

import pandas as pd

from autoreel.database import session_scope
from autoreel.models import Clip, PostMetadata, PostMetrics, PostStatus, ScheduledPost
from autoreel.publish.scheduler import as_local

MIN_POSTS = 5  # below this, comparisons are just noise
STRONG_EVIDENCE = 10


@dataclass
class Advice:
    title: str
    detail: str
    based_on: int  # number of posts behind this advice
    strength: str  # "early signal" or "consistent pattern"


@dataclass
class AnalyticsReport:
    table: pd.DataFrame
    totals: dict[str, float]
    advice: list[Advice] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _length_bucket(seconds: float) -> str:
    if seconds < 45:
        return "short (<45s)"
    if seconds <= 75:
        return "medium (45-75s)"
    return "long (>75s)"


def _time_bucket(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "night"


def build_table() -> pd.DataFrame:
    """One row per published Reel, using its newest snapshot."""
    rows = []
    with session_scope() as session:
        posts = session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHED).all()
        for post in posts:
            snap = (
                session.query(PostMetrics)
                .filter_by(post_id=post.id)
                .order_by(PostMetrics.collected_at.desc())
                .first()
            )
            clip = session.get(Clip, post.clip_id)
            meta = session.query(PostMetadata).filter_by(clip_id=post.clip_id).first()
            posted = as_local(post.published_at or post.scheduled_at)
            duration = clip.duration if clip else None
            rows.append(
                {
                    "post_id": post.id,
                    "title": post.title,
                    "permalink": post.permalink,
                    "posted": posted,
                    "hour": posted.hour,
                    "time_of_day": _time_bucket(posted.hour),
                    "weekday": posted.strftime("%A"),
                    "kind": clip.kind if clip else None,
                    "duration": duration,
                    "length": _length_bucket(duration) if duration else None,
                    "ai_score": clip.engagement_score if clip else None,
                    "category": meta.category if meta else None,
                    "hashtags": len(meta.hashtags) if meta else 0,
                    "views": snap.views if snap else None,
                    "reach": snap.reach if snap else None,
                    "likes": snap.likes if snap else None,
                    "comments": snap.comments if snap else None,
                    "saved": snap.saved if snap else None,
                    "shares": snap.shares if snap else None,
                    "avg_watch_s": (snap.avg_watch_ms or 0) / 1000 if snap else None,
                    "collected": snap is not None,
                }
            )
    table = pd.DataFrame(rows)
    if table.empty:
        return table
    interactions = table[["likes", "comments", "saved", "shares"]].fillna(0).sum(axis=1)
    reach = table["reach"].where(table["reach"] > 0)
    table["engagement_rate"] = (interactions / reach).round(4)
    table["watch_ratio"] = (table["avg_watch_s"] / table["duration"]).round(3)
    return table.sort_values("posted", ascending=False).reset_index(drop=True)


def _strength(n: int) -> str:
    return "consistent pattern" if n >= STRONG_EVIDENCE else "early signal"


def _compare_groups(data: pd.DataFrame, column: str, label: str) -> Advice | None:
    groups = data.groupby(column)["views"].agg(["median", "count"])
    groups = groups[groups["count"] >= 2]  # need at least 2 posts per group
    if len(groups) < 2:
        return None
    best, worst = groups["median"].idxmax(), groups["median"].idxmin()
    if groups.loc[worst, "median"] <= 0:
        lift = None
    else:
        lift = groups.loc[best, "median"] / groups.loc[worst, "median"]
    if lift is not None and lift < 1.2:
        return None  # difference too small to matter
    detail = (
        f"{label} '{best}' gets a median of {groups.loc[best, 'median']:.0f} views vs "
        f"{groups.loc[worst, 'median']:.0f} for '{worst}'" + (f" ({lift:.1f}x)." if lift else ".")
    )
    n = int(groups["count"].sum())
    return Advice(f"Best {label}: {best}", detail, n, _strength(n))


def build_report() -> AnalyticsReport:
    table = build_table()
    if table.empty:
        return AnalyticsReport(table, {}, notes=["No published Reels yet."])

    data = table[table["collected"] & table["views"].notna()]
    totals = {
        "posts": float(len(table)),
        "views": float(data["views"].sum()),
        "likes": float(data["likes"].fillna(0).sum()),
        "saved": float(data["saved"].fillna(0).sum()),
        "shares": float(data["shares"].fillna(0).sum()),
        "median_engagement_rate": float(data["engagement_rate"].median())
        if data["engagement_rate"].notna().any()
        else 0.0,
    }
    report = AnalyticsReport(table, totals)

    if data.empty:
        report.notes.append(
            "Numbers not collected yet. Run: python -m autoreel.cli analytics-collect"
        )
        return report
    if len(data) < MIN_POSTS:
        report.notes.append(
            f"Only {len(data)} Reel(s) with numbers. Suggestions start after {MIN_POSTS} posts, "
            "because fewer posts are mostly luck, not patterns."
        )
        return report

    for column, label in [
        ("time_of_day", "posting time"),
        ("length", "clip length"),
        ("kind", "clip type"),
        ("category", "category"),
    ]:
        advice = _compare_groups(data, column, label)
        if advice:
            report.advice.append(advice)

    watched = data[data["watch_ratio"].notna() & (data["watch_ratio"] > 0)]
    if len(watched) >= MIN_POSTS:
        ratio = watched["watch_ratio"].median()
        if ratio < 0.4:
            report.advice.append(
                Advice(
                    "Viewers leave early",
                    f"On average people watch {ratio:.0%} of each clip. Try stronger hooks in the "
                    "first 3 seconds, or a shorter preferred length.",
                    len(watched),
                    _strength(len(watched)),
                )
            )
        elif ratio > 0.7:
            report.advice.append(
                Advice(
                    "People watch to the end",
                    f"Viewers watch {ratio:.0%} of each clip on average. You can try slightly "
                    "longer clips.",
                    len(watched),
                    _strength(len(watched)),
                )
            )

    scored = data[data["ai_score"].notna()]
    if len(scored) >= MIN_POSTS:
        # Spearman = Pearson correlation of the ranks (no SciPy needed)
        corr = scored["ai_score"].rank().corr(scored["views"].rank())
        if pd.notna(corr):
            verdict = (
                "predicts views well"
                if corr > 0.5
                else "partly predicts views"
                if corr > 0.2
                else "does not predict views yet"
            )
            report.advice.append(
                Advice(
                    "How good is the AI clip score?",
                    f"The planner's engagement score {verdict} (rank correlation {corr:.2f}).",
                    len(scored),
                    _strength(len(scored)),
                )
            )
    if not report.advice:
        report.notes.append("No clear patterns yet: your posts perform similarly. Keep posting!")
    return report
