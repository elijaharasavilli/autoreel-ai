"""AutoReel learns from its own results.

After enough Reels have numbers, it finds what your audience responds to and
feeds that back into caption writing:
1. your best-performing captions become examples for the AI ("write like these"),
2. simple, measured lessons, e.g. "captions with a question get 2.1x more comments".
Every lesson says how many posts it is based on, and nothing changes before
MIN_POSTS Reels have numbers, because a few posts are mostly luck.
"""

from dataclasses import dataclass, field

import pandas as pd

from autoreel.database import session_scope
from autoreel.models import PostMetadata, PostMetrics, PostStatus, ScheduledPost
from autoreel.publish.scheduler import as_utc

MIN_POSTS = 6
TOP_EXAMPLES = 3


@dataclass
class Lessons:
    based_on: int
    examples: list[str] = field(default_factory=list)  # best captions (text only)
    insights: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.based_on >= MIN_POSTS


def performance_table(account_key: str | None = None) -> pd.DataFrame:
    """Numbers of every published Reel (of one account, if given)."""
    keys = {}
    if account_key:
        from autoreel.publish.account import post_account_keys

        keys = post_account_keys()
    rows = []
    with session_scope() as session:
        posts = session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHED).all()
        for post in posts:
            if account_key and keys.get(post.video_id) != account_key:
                continue
            snap = (
                session.query(PostMetrics)
                .filter_by(post_id=post.id)
                .order_by(PostMetrics.collected_at.desc())
                .first()
            )
            meta = session.query(PostMetadata).filter_by(clip_id=post.clip_id).first()
            if snap is None or snap.views is None or meta is None or not post.published_at:
                continue
            hours = max(
                (as_utc(snap.collected_at) - as_utc(post.published_at)).total_seconds() / 3600, 1
            )
            first_line = meta.caption.strip().split("\n")[0] if meta.caption else ""
            rows.append(
                {
                    "caption": meta.caption,
                    "views": snap.views,
                    "views_per_hour": snap.views / hours,
                    "comments": snap.comments or 0,
                    "shares": snap.shares or 0,
                    "saved": snap.saved or 0,
                    "has_question": "?" in meta.caption,
                    "hook_length": len(first_line),
                    "hashtags": len(meta.hashtags or []),
                }
            )
    table = pd.DataFrame(rows)
    if not table.empty:
        # one score: reach plus the signals Instagram rewards most (shares, saves, comments)
        table["score"] = (
            table["views_per_hour"].rank(pct=True) * 0.5
            + (table["shares"] + table["saved"]).rank(pct=True) * 0.3
            + table["comments"].rank(pct=True) * 0.2
        )
    return table


def _compare(table: pd.DataFrame, column: str, metric: str, yes: str, no: str) -> str | None:
    groups = table.groupby(column)[metric].median()
    counts = table.groupby(column)[metric].count()
    if len(groups) < 2 or counts.min() < 2:
        return None
    a, b = groups.get(True, 0), groups.get(False, 0)
    if min(a, b) <= 0:
        return None
    ratio = max(a, b) / min(a, b)
    if ratio < 1.3:
        return None
    better = yes if a > b else no
    return f"{better} got {ratio:.1f}x more {metric.replace('_', ' ')} (median)"


def learn(account_key: str | None = None) -> Lessons:
    """Each account learns from its own Reels (a Telugu audience is not a Hindi one)."""
    table = performance_table(account_key)
    lessons = Lessons(based_on=len(table))
    if not lessons.ready:
        return lessons
    best = table.sort_values("score", ascending=False).head(TOP_EXAMPLES)
    lessons.examples = [c.split("\n#")[0].strip()[:400] for c in best["caption"]]

    found = _compare(
        table, "has_question", "comments", "Captions WITH a question", "Captions WITHOUT a question"
    )
    if found:
        lessons.insights.append(found)
    table["short_hook"] = table["hook_length"] <= 70
    found = _compare(
        table,
        "short_hook",
        "views_per_hour",
        "Short first lines (70 chars or less)",
        "Longer first lines",
    )
    if found:
        lessons.insights.append(found)
    table["many_tags"] = table["hashtags"] >= 7
    found = _compare(
        table,
        "many_tags",
        "views_per_hour",
        "Captions with 7+ hashtags",
        "Captions with fewer hashtags",
    )
    if found:
        lessons.insights.append(found)
    return lessons


def caption_guidance(account_key: str | None = None) -> str:
    """Text added to the caption prompt. Empty until there is enough data."""
    lessons = learn(account_key)
    if not lessons.ready:
        return ""
    parts = [f"What worked best on this account (from {lessons.based_on} Reels):"]
    parts += [f"- {insight}" for insight in lessons.insights]
    if lessons.examples:
        parts.append(
            "Captions that performed best (match their style and energy, not their story):"
        )
        parts += [f'Example {i}: "{text}"' for i, text in enumerate(lessons.examples, 1)]
    return "\n".join(parts)
