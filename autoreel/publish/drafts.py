"""Take a posted Reel off Instagram and keep it here as a draft.

Instagram's API can't create drafts inside the Instagram app, so the draft lives in
AutoReel: fix its caption (or subtitles, cover...) in the dashboard, then post it
again with one tap or one Telegram command. Later parts of the series wait for it,
so the story stays in order (or drop the draft to let them continue).
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.config import Settings
from autoreel.database import session_scope
from autoreel.models import Clip, PostedComment, PostStatus, ScheduledPost, StoryPost, Video
from autoreel.publish.instagram import InstagramError

CONFIRM_SECONDS = 120


@dataclass
class DeleteOutcome:
    title: str
    reel_deleted: bool
    notes: list[str]


def _simple(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _match(posts: list[ScheduledPost], query: str, session) -> ScheduledPost | None:
    """'last', 'frank 3', 'weak part 2', '3' ... -> the newest matching post."""
    words = query.lower().replace("part", " ").split()
    numbers = [int(w) for w in words if w.isdigit()]
    names = [w for w in words if not w.isdigit() and w != "last"]
    wanted_name = _simple(" ".join(names))
    for post in posts:
        if wanted_name and wanted_name not in _simple(post.title):
            continue
        if numbers:
            clip = session.get(Clip, post.clip_id)
            part = clip.part_number if clip else None
            if part is None:
                found = re.search(r"part\s*(\d+)", post.title.lower())
                part = int(found.group(1)) if found else None
            if part != numbers[0]:
                continue
        return post
    return None


def find_post(query: str, status: PostStatus) -> tuple[str, str] | None:
    """(post_id, title) of the newest post with that status matching the words."""
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(ScheduledPost.status == status)
            .order_by(ScheduledPost.published_at.desc(), ScheduledPost.scheduled_at.desc())
            .all()
        )
        post = _match(posts, query or "last", session)
        return (post.id, post.title) if post else None


def can_post_again(post_id: str, settings: Settings | None = None) -> bool:
    """A draft needs its rendered clip or the full video to be posted again."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        video = session.get(Video, post.video_id)
        files = [Path(post.video_path)] if post.video_path else []
        if video:
            files.append(Path(video.stored_path))
    return any(f.is_file() for f in files)


def take_down(client, post_id: str) -> DeleteOutcome:
    """Delete the Reel (and its Story and 'Part N is out' comment); keep it as a draft."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        if post is None or post.status != PostStatus.PUBLISHED or not post.media_id:
            raise InstagramError("That post is not live on Instagram.")
        title, media_id, permalink = post.title, post.media_id, post.permalink
        stories = [
            s.media_id for s in session.query(StoryPost).filter_by(post_id=post_id) if s.media_id
        ]
        comments = [c.comment_id for c in session.query(PostedComment).filter_by(post_id=post_id)]

    client.delete(media_id)  # if this fails, nothing is changed here
    notes = []
    for story_id in stories:
        try:
            client.delete(story_id)
            notes.append("Story deleted")
        except InstagramError:
            notes.append("Story already gone (Stories end after 24 hours)")
    for comment_id in comments:
        try:
            client.delete(comment_id)
            notes.append("'Part is out' comment deleted")
        except InstagramError as exc:
            notes.append(f"comment not deleted ({exc})")

    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        post.status = PostStatus.DRAFT
        post.media_id = None
        post.permalink = None
        post.container_id = None
        post.last_error = (
            f"Draft: taken off Instagram on {datetime.now():%d %b %H:%M} ({permalink})"
        )
        session.query(PostedComment).filter_by(post_id=post_id).delete()
    return DeleteOutcome(title, True, notes)


def list_drafts() -> list[tuple[str, str]]:
    with session_scope() as session:
        return [
            (p.id, p.title)
            for p in session.query(ScheduledPost)
            .filter_by(status=PostStatus.DRAFT)
            .order_by(ScheduledPost.scheduled_at)
            .all()
        ]


def post_draft(post_id: str) -> None:
    """Back in the queue right away; rendered again with the current settings and caption."""
    from autoreel.publish.publisher import repost

    repost(post_id)


def drop_draft(post_id: str) -> None:
    """Forget the draft, so the next parts of the series can go out without it."""
    with session_scope() as session:
        session.get(ScheduledPost, post_id).status = PostStatus.CANCELLED


# ------------------------------------------------------------------ Telegram flow
def ask_to_delete(query: str, settings: Settings) -> str:
    from autoreel.automation.state import update_state

    found = find_post(query, PostStatus.PUBLISHED)
    if not found:
        return "No posted Reel matches that. Try /delete last or /delete frank 3."
    post_id, title = found
    expires = (datetime.now(UTC) + timedelta(seconds=CONFIRM_SECONDS)).isoformat()
    update_state(settings, pending_delete={"post_id": post_id, "expires": expires})
    warning = (
        ""
        if can_post_again(post_id, settings)
        else ("\nWarning: its video files were already cleaned up, so it can't be posted again.")
    )
    return (
        f"Delete {title} from Instagram?\n"
        "It is kept as a draft here: edit it, then /postdraft to post it again. "
        "Its views and likes on Instagram will be lost.\n"
        f"Send /confirm within 2 minutes, or /cancel.{warning}"
    )


def confirm_delete(settings: Settings) -> str:
    from autoreel.automation.state import load_state, update_state
    from autoreel.publish.account import account_for_post, get_client

    pending = load_state(settings).get("pending_delete")
    update_state(settings, pending_delete=None)
    if not pending:
        return "Nothing to confirm. Use /delete first."
    if datetime.fromisoformat(pending["expires"]) < datetime.now(UTC):
        return "Too late: 2 minutes passed. Send /delete again."
    try:
        client, _ = get_client(settings, account=account_for_post(pending["post_id"], settings))
        outcome = take_down(client, pending["post_id"])
    except InstagramError as exc:
        text = str(exc)
        if "permission" in text.lower() or "(#10)" in text or "(#200)" in text:
            return (
                "Instagram refused the deletion: your token doesn't have the permission "
                "to delete posts. Delete it in the Instagram app instead."
            )
        return f"Could not delete: {text[:300]}"
    extra = "".join(f"\n- {n}" for n in outcome.notes)
    return (
        f"Deleted {outcome.title} from Instagram. It's saved as a draft.{extra}\n"
        "Edit it in the dashboard, then /postdraft to post it again. "
        "Later parts of this series wait for it (or /dropdraft to let them go on)."
    )


def drafts_text() -> str:
    drafts = list_drafts()
    if not drafts:
        return "No drafts."
    return (
        "Drafts:\n"
        + "\n".join(f"- {title}" for _, title in drafts)
        + ("\nPost one again: /postdraft frank 3 (or just /postdraft if there is one).")
    )


def post_draft_command(query: str) -> str:
    drafts = list_drafts()
    if not drafts:
        return "No drafts."
    if not query and len(drafts) > 1:
        return drafts_text()
    found = find_post(query, PostStatus.DRAFT) if query else drafts[0]
    if not found:
        return "No draft matches that. Send /drafts to see them."
    post_id, title = found
    if not can_post_again(post_id):
        return f"{title} can't be posted again: its video files are gone."
    post_draft(post_id)
    return f"{title} goes back on Instagram within a few minutes (with your latest edits)."


def drop_draft_command(query: str) -> str:
    drafts = list_drafts()
    if not drafts:
        return "No drafts."
    if not query and len(drafts) > 1:
        return drafts_text()
    found = find_post(query, PostStatus.DRAFT) if query else drafts[0]
    if not found:
        return "No draft matches that."
    drop_draft(found[0])
    return f"Removed the draft {found[1]}. The next parts of the series continue as scheduled."
