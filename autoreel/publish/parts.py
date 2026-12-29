"""The parts of a series: which one was before, which one must wait, and "Part N is out"."""

from autoreel.database import session_scope
from autoreel.models import Clip, PostStatus, ScheduledPost
from autoreel.series.service import get_series


def previous_part_post(clip_id: str) -> tuple[ScheduledPost | None, Clip | None]:
    """The post of Part N-1 of the same series (if it was posted)."""
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if (
            clip is None
            or clip.kind != "sequential"
            or not clip.part_number
            or clip.part_number < 2
        ):
            return None, clip
        from autoreel.series.service import previous_chain_clip

        previous_clip = previous_chain_clip(session, clip)
        if previous_clip is None:
            return None, clip
        post = (
            session.query(ScheduledPost)
            .filter_by(clip_id=previous_clip.id, status=PostStatus.PUBLISHED)
            .first()
        )
        session.expunge_all()
        return post, clip


def waiting_for_part(post_id: str) -> str | None:
    """Parts go out in order: Part 4 waits while an earlier part is not posted yet."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        clip = session.get(Clip, post.clip_id) if post else None
        if clip is None or clip.kind != "sequential" or not clip.part_number:
            return None
        from autoreel.series.service import chain_plan_ids

        earlier = (
            session.query(Clip)
            .filter(
                Clip.plan_id.in_(chain_plan_ids(session, clip)),
                Clip.kind == "sequential",
                Clip.part_number < clip.part_number,
            )
            .all()
        )
        earlier_ids = {c.id: c.part_number for c in earlier}
        blocking = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.clip_id.in_(earlier_ids),
                ScheduledPost.status.in_(
                    [
                        PostStatus.SCHEDULED,
                        PostStatus.PUBLISHING,
                        PostStatus.FAILED,
                        PostStatus.DRAFT,
                    ]
                ),
            )
            .all()
        )
        if not blocking:
            return None
        first = min(earlier_ids[b.clip_id] for b in blocking)
        return f"Waiting for Part {first} to be posted first"


def part_out_message(video_id: str, part_number: int) -> str:
    """'Sand Falling • Part 4 is out now!' in the account's language, with its @handle."""
    from autoreel.captions.locale import part_out
    from autoreel.publish.account import account_for_video

    series = get_series(video_id)
    account = account_for_video(video_id)
    name = f"{series.name} \u2022 " if series else ""
    handle = f" @{account.username}" if account and account.username else ""
    tag = f" #{series.hashtag}" if series else ""
    language = account.writes_in if account else "en"
    return part_out(language, name, part_number, handle, tag)
