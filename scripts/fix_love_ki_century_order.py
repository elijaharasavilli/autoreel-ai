"""One-time fix (17 Dec 2026): put the three Love Ki Century videos in story order.

Story order:  1st 36:50 (4b725...)   2nd 41:04 (c6962...)   3rd 42:47 (fd5af...)

It keeps the videos and their Hindi text. It only:
  1. names all three "Love Ki Century" and sets their order,
  2. plans the parts again, oldest first, so the numbering runs 1, 2, 3 ... across all three,
  3. writes the captions again.
Nothing is posted. Approve the parts in the dashboard afterwards.

Run from the project folder:
    .venv\\Scripts\\python scripts\\fix_love_ki_century_order.py
"""

import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ORDER = ["4b725b607c764350ac9de854ebc0eb6f", "c6962c9f30c84c0d8ac7729465064069",
         "fd5af990eac644d69bd8a4b3fb7c0cca"]  # fmt: skip
NAME = "Love Ki Century"


def main(order=ORDER, settings=None, steps=None) -> int:
    from autoreel.automation.pipeline import continue_video
    from autoreel.config import get_settings
    from autoreel.database import init_db, session_scope
    from autoreel.models import Clip, PostStatus, ScheduledPost, Series, Video
    from autoreel.publish.account import post_account_keys
    from autoreel.series.service import series_chain

    settings = settings or get_settings()
    init_db()
    with session_scope() as session:
        videos = [session.get(Video, vid) for vid in order]
        if any(v is None for v in videos):
            missing = [vid for vid, v in zip(order, videos, strict=True) if v is None]
            print(f"[STOP] Video(s) not found: {', '.join(missing)}. Nothing changed.")
            return 1
        from autoreel.series.service import latest_plan_id

        latest = {latest_plan_id(session, vid) for vid in order}
        posts = session.query(ScheduledPost).filter(ScheduledPost.video_id.in_(order)).all()
        live = []
        for post in posts:
            clip = session.get(Clip, post.clip_id)
            if post.status == PostStatus.PUBLISHING or (
                post.status == PostStatus.PUBLISHED and clip is not None and clip.plan_id in latest
            ):
                live.append(post.title)
        if live:
            print("[STOP] These parts of the new plan are posting or on Instagram already:")
            for title in live:
                print(f"   {title}")
            print("Nothing changed. Send Claude a photo of this.")
            return 1
        cancelled = 0
        for post in posts:  # parts planned in the wrong order: they get new numbers
            if post.status in (PostStatus.SCHEDULED, PostStatus.FAILED, PostStatus.DRAFT):
                post.status = PostStatus.CANCELLED
                cancelled += 1
        old_posted = sum(p.status == PostStatus.PUBLISHED for p in posts)
        rows = [session.query(Series).filter_by(video_id=vid).first() for vid in order]
        if any(r is None for r in rows):
            print("[STOP] A video has no series name. Nothing changed.")
            return 1
        start = min(r.created_at for r in rows)
        for i, row in enumerate(rows):
            row.name = NAME
            row.created_at = start + timedelta(minutes=i)
        names = [v.original_filename for v in videos]
    keys = post_account_keys(settings)
    if len({keys.get(vid, "") for vid in order}) != 1:
        print("[STOP] The three videos are on different channels. Nothing changed.")
        return 1
    if series_chain(order[-1]) != list(order):
        print("[STOP] The order could not be set. Nothing changed after the names.")
        return 1
    print(f"Order set: {' -> '.join(names)} (channel: {keys.get(order[0], '')})")
    print(f"{cancelled} scheduled part(s) cancelled (they get new numbers now).")
    if old_posted:
        print(f"{old_posted} old part(s) marked as posted are from the old version: ignored.")

    for i, vid in enumerate(order, 1):
        print(f"Planning piece {i} of 3 again ({names[i - 1]})... (a few minutes)")
        result = continue_video(vid, names[i - 1], f"Piece {i} of {NAME}.", settings, steps)
        if not result.ok:
            print(f"[ERROR] {result.message}")
            return 1
        with session_scope() as session:
            from autoreel.series.service import latest_plan_id

            plan_id = latest_plan_id(session, vid)
            parts = sorted(
                c.part_number
                for c in session.query(Clip).filter_by(plan_id=plan_id, kind="sequential").all()
            )
        print(f"[OK] Piece {i}: Part {parts[0]} to Part {parts[-1]}")
    print("Done. Open the dashboard, check the parts, approve them, then schedule.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
