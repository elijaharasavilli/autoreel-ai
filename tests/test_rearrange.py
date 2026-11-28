from datetime import UTC, datetime, timedelta

from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipPlan,
    ClipStatus,
    PostStatus,
    ProcessingMode,
    ScheduledPost,
    Series,
    Video,
)
from autoreel.publish.scheduler import as_local, local_now, rearrange_waiting


def _series(vid: str, name: str, created: datetime, parts: int, published: int):
    now = datetime.now(UTC)
    with session_scope() as session:
        session.add(Video(id=vid, original_filename=f"{vid}.mp4", stored_path=f"{vid}.mp4"))
        session.flush()
        session.add(
            Series(
                video_id=vid,
                name=name,
                hashtag=name.replace(" ", ""),
                color="FF7A00",
                created_at=created,
            )
        )
        plan = ClipPlan(video_id=vid, mode=ProcessingMode.SEQUENTIAL, embedder="tfidf")
        session.add(plan)
        session.flush()
        for n in range(1, parts + 1):
            clip = Clip(
                plan_id=plan.id,
                video_id=vid,
                kind="sequential",
                part_number=n,
                start=0,
                end=100,
                duration=100,
                status=ClipStatus.APPROVED,
            )
            session.add(clip)
            session.flush()
            done = n <= published
            session.add(
                ScheduledPost(
                    clip_id=clip.id,
                    video_id=vid,
                    title=f"{name} \u2022 Part {n}",
                    scheduled_at=now + timedelta(days=9 - n),  # deliberately jumbled
                    published_at=now if done else None,
                    status=PostStatus.PUBLISHED if done else PostStatus.SCHEDULED,
                )
            )


def test_rearrange_from_tomorrow_keeps_order_and_lanes(app_env):
    _series("a", "F-Rank Trash", datetime(2026, 1, 1, tzinfo=UTC), parts=6, published=2)
    _series("b", "They Call Him Weak", datetime(2026, 1, 2, tzinfo=UTC), parts=6, published=2)

    results = rearrange_waiting()
    assert len(results) == 8  # published parts untouched
    tomorrow = local_now().date() + timedelta(days=1)
    first_day = [(t, w.strftime("%H:%M")) for t, w in results if w.date() == tomorrow]
    assert first_day == [
        ("F-Rank Trash \u2022 Part 3", "10:00"),
        ("They Call Him Weak \u2022 Part 3", "13:00"),
        ("F-Rank Trash \u2022 Part 4", "18:00"),
        ("They Call Him Weak \u2022 Part 4", "21:00"),
    ]
    second_day = [t for t, w in results if w.date() == tomorrow + timedelta(days=1)]
    assert second_day[0] == "F-Rank Trash \u2022 Part 5" and len(second_day) == 4
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHED):
            assert as_local(post.published_at).date() <= local_now().date()


def test_rearrange_telegram_command(app_env):
    from autoreel.automation.autopilot import handle_command

    assert handle_command("/rearrange", app_env) == "Nothing waiting to be posted."
    _series("a", "F-Rank Trash", datetime(2026, 1, 1, tzinfo=UTC), parts=4, published=2)
    reply = handle_command("/rearrange", app_env)
    assert reply.startswith("Rearranged from tomorrow") and "Part 3" in reply
