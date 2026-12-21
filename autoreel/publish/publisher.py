"""Publish due posts: the background worker runs this every minute."""

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.captions.service import final_caption, get_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.probe import probe_video
from autoreel.media.tools import MediaError, find_tool, run_tool, short_error
from autoreel.models import (
    Clip,
    PostClaim,
    PostedComment,
    PostStatus,
    ScheduledPost,
    SeriesComment,
    StoryPost,
)
from autoreel.publish.instagram import InstagramError
from autoreel.publish.tunnel import TunnelError, public_urls_for
from autoreel.render.cover import make_cover
from autoreel.series.service import get_series

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
TUNNEL_ATTEMPTS = 6  # the public link failing is never the video's fault: try longer
RETRY_DELAY = timedelta(minutes=15)
POLL_SECONDS = 30
MAX_WAIT_SECONDS = 15 * 60
STALE_AFTER = timedelta(minutes=30)
# A post that a program that is still running has been on for this long is stuck too
# (a long YouTube upload on a slow connection can take well over an hour).
CLAIM_TIMEOUT = timedelta(hours=3)


STORY_MAX_SECONDS = 59.0  # Stories posted through the API are limited to about a minute


@dataclass
class PublishResult:
    post_id: str
    title: str
    status: str  # published, retry, failed, dry-run
    message: str = ""
    permalink: str | None = None
    story: str | None = None  # "posted", or why the Story was not posted
    comment: str | None = None  # "Part N is out" comment on the previous part


def prepare_story_video(path: Path) -> Path:
    """Stories must be short: longer clips get a copy cut to the first 59 seconds."""
    if probe_video(path).duration_seconds <= STORY_MAX_SECONDS + 0.5:
        return path
    story = path.with_name(path.stem + ".story.mp4")
    if story.exists() and story.stat().st_mtime >= path.stat().st_mtime:
        return story
    result = run_tool(
        [
            find_tool("ffmpeg"),
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-t",
            f"{STORY_MAX_SECONDS:.0f}",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(story),
        ],
        timeout=300,
    )
    if result.returncode != 0:
        story.unlink(missing_ok=True)
        raise MediaError(f"Could not make the Story version: {short_error(result.stderr)}")
    return story


def post_video_ready(path: Path) -> bool:
    return bool(str(path)) and str(path) not in (".", "") and path.exists() and path.is_file()


def clip_render_outdated(clip_id: str, path: Path) -> bool:
    """True if the file on disk was made with older settings (e.g. subtitles now off)."""
    from autoreel.models import Render

    with session_scope() as session:
        latest = (
            session.query(Render)
            .filter_by(clip_id=clip_id, status="done")
            .order_by(Render.created_at.desc())
            .first()
        )
        if latest is None or Path(latest.output_path) != path:
            return False
        settings = latest.settings or {}
        video_id = latest.video_id
    from autoreel.media.video_options import video_has_own_subtitles

    return video_has_own_subtitles(video_id, detect_if_unknown=False) and settings.get(
        "theme"
    ) not in (None, "none")


def repost(post_id: str) -> None:
    """Put a published post back in the queue (e.g. you deleted it on Instagram)."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        if post is None:
            raise InstagramError(f"No post {post_id}")
        post.status = PostStatus.SCHEDULED
        post.scheduled_at = datetime.now(UTC)
        post.media_id = None
        post.permalink = None
        post.published_at = None
        post.container_id = None
        post.attempts = 0
        post.last_error = None
        post.video_path = ""  # render again with the current settings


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


def _comment_on_previous_part(client, post_id: str, clip_id: str) -> str | None:
    """On Part N-1: 'Sand Falling • Part N is out now!'"""
    previous, clip = previous_part_post(clip_id)
    if previous is None or clip is None or not previous.media_id:
        return None
    message = part_out_message(clip.video_id, clip.part_number)
    try:
        comment_id = client.comment(previous.media_id, message)
        status, error, note = "posted", None, f"comment on Part {clip.part_number - 1}: posted"
        with session_scope() as session:
            session.add(
                PostedComment(post_id=post_id, on_media_id=previous.media_id, comment_id=comment_id)
            )
    except InstagramError as exc:
        status, error, note = "failed", str(exc)[:500], f"comment not posted ({exc})"
    with session_scope() as session:
        session.add(
            SeriesComment(post_id=post_id, on_post_id=previous.id, status=status, error=error)
        )
    return note


def _save_story(post_id: str, status: str, media_id: str | None = None, error: str | None = None):
    with session_scope() as session:
        session.add(StoryPost(post_id=post_id, status=status, media_id=media_id, error=error))


def _update(post_id: str, **fields) -> None:
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        for name, value in fields.items():
            setattr(post, name, value)


def _wait_until_ready(client, container_id: str, sleep, poll_seconds, max_wait) -> None:
    waited = 0.0
    while True:
        code, detail = client.container_status(container_id)
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            error = InstagramError(
                f"Instagram could not process the video ({code}: {detail})", transient=True
            )
            error.processing = True  # often a hiccup on Instagram's side: try once more
            raise error
        if waited >= max_wait:
            raise InstagramError("Instagram is still processing the video.", transient=True)
        sleep(poll_seconds)
        waited += poll_seconds


def publish_post(
    post_id: str,
    client,
    ig_id: str,
    url_provider: Callable = public_urls_for,
    settings: Settings | None = None,
    sleep=time.sleep,
    poll_seconds: float = POLL_SECONDS,
    max_wait: float = MAX_WAIT_SECONDS,
) -> PublishResult:
    settings = settings or get_settings()
    with session_scope() as session:
        # Claim the post in one step: if another worker already took it, do nothing.
        claimed = (
            session.query(ScheduledPost)
            .filter_by(id=post_id, status=PostStatus.SCHEDULED)
            .update(
                {
                    ScheduledPost.status: PostStatus.PUBLISHING,
                    ScheduledPost.attempts: ScheduledPost.attempts + 1,
                },
                synchronize_session=False,
            )
        )
        post = session.get(ScheduledPost, post_id)
        title = post.title if post else ""
        if not claimed:
            return PublishResult(post_id, title, "skipped", "already being handled")
        _record_claim(session, post_id)
        from autoreel.relay.handover import is_on_server

        if is_on_server(session, post_id):  # the cloud server posts this one
            session.rollback()
            return PublishResult(post_id, title, "skipped", "the cloud server posts this one")
        session.refresh(post)
        clip_id, path, attempts = post.clip_id, Path(post.video_path), post.attempts - 1

    try:
        if not post_video_ready(path) or clip_render_outdated(clip_id, path):
            from autoreel.render.service import render_clip_now

            path = render_clip_now(clip_id, settings)  # (re)render with the current settings
            _update(post_id, video_path=str(path))
        meta = get_post(clip_id)
        if meta is None or not meta.caption.strip():
            raise InstagramError("This clip has no caption text. Write one before posting.")
        caption = final_caption(meta)
        used, total = client.publishing_limit(ig_id)
        if used >= total:
            raise InstagramError(f"Daily Instagram limit reached ({used}/{total}).", transient=True)

        cover = None
        try:
            cover = make_cover(clip_id, settings=settings)  # fresh cover with current text
        except (MediaError, OSError) as exc:
            log.warning("No cover for %s: %s", title, exc)
        story_file, story_note = None, None
        if settings.publish_also_story:
            try:
                story_file = prepare_story_video(path)
            except (MediaError, OSError) as exc:
                story_note = f"not posted ({exc})"
        files = [path] + ([cover] if cover else []) + ([story_file] if story_file else [])
        provider_kwargs = (
            {"cloudflared": settings.cloudflared_path} if url_provider is public_urls_for else {}
        )
        story_container = None
        with url_provider(files, **provider_kwargs) as urls:
            container_id = client.create_reel(
                ig_id,
                urls[0],
                caption,
                settings.publish_share_to_feed,
                cover_url=urls[1] if cover else None,
                thumb_offset_ms=1500,  # never the black first frame
            )
            _update(post_id, container_id=container_id, caption=caption)
            _wait_until_ready(client, container_id, sleep, poll_seconds, max_wait)
            if story_file:
                try:  # a Story problem must never stop the Reel
                    story_container = client.create_story(ig_id, urls[-1])
                    _wait_until_ready(client, story_container, sleep, poll_seconds, max_wait)
                except InstagramError as exc:
                    story_container, story_note = None, f"not posted ({exc})"
        media_id = client.publish(ig_id, container_id)
        try:
            permalink = client.media_info(media_id).get("permalink")
        except InstagramError:
            permalink = None
        _update(
            post_id,
            status=PostStatus.PUBLISHED,
            media_id=media_id,
            permalink=permalink,
            published_at=datetime.now(UTC),
            last_error=None,
        )
        if story_container:
            try:
                story_media = client.publish(ig_id, story_container)
                _save_story(post_id, "published", media_id=story_media)
                story_note = "posted"
            except InstagramError as exc:
                story_note = f"not posted ({exc})"
        if story_note and story_note != "posted":
            _save_story(post_id, "failed", error=story_note[:1000])
        comment_note = None
        if settings.publish_next_part_comment:
            comment_note = _comment_on_previous_part(client, post_id, clip_id)
        return PublishResult(
            post_id, title, "published", "Posted!", permalink, story_note, comment_note
        )
    except Exception as exc:  # decide: try again later, or give up
        transient = getattr(exc, "transient", False) or not isinstance(exc, InstagramError)
        processing = getattr(exc, "processing", False)
        if processing and attempts > 0:
            transient = False  # Instagram refused the same video twice: needs a look
        message = str(exc)[:1000]
        limit = TUNNEL_ATTEMPTS if isinstance(exc, TunnelError) else MAX_ATTEMPTS
        if transient and attempts + 1 < limit:
            fields = {}
            if processing:  # make the video file again before the next try
                fields["video_path"] = ""
                message = f"{message} Trying once more with a freshly made video."
            _update(
                post_id,
                status=PostStatus.SCHEDULED,
                scheduled_at=datetime.now(UTC) + RETRY_DELAY * (attempts + 1),
                last_error=message,
                **fields,
            )
            return PublishResult(post_id, title, "retry", message)
        _update(post_id, status=PostStatus.FAILED, last_error=message)
        return PublishResult(post_id, title, "failed", message)


def due_posts(now: datetime | None = None, account_key: str | None = None) -> list[str]:
    """Posts whose time has come (only one account's, if given).

    Posts handed over to the cloud server are left to it.
    """
    now = now or datetime.now(UTC)
    keys = {}
    if account_key is not None:
        from autoreel.publish.account import post_account_keys

        keys = post_account_keys()
    from autoreel.relay.handover import posts_on_server

    on_server = posts_on_server()
    with session_scope() as session:
        return [
            p.id
            for p in session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED, ScheduledPost.scheduled_at <= now)
            .order_by(ScheduledPost.scheduled_at)
            .all()
            if p.id not in on_server
            and (account_key is None or keys.get(p.video_id, account_key) == account_key)
        ]


LATE_AFTER = timedelta(minutes=30)


def late_posts(now: datetime | None = None) -> list[tuple[str, str, datetime, str]]:
    """Laptop posts still waiting 30+ minutes after their time: (id, title, due, why)."""
    from autoreel.relay.handover import posts_on_server

    now = now or datetime.now(UTC)
    on_server = posts_on_server()
    late = []
    with session_scope() as session:
        for post in (
            session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED)
            .order_by(ScheduledPost.scheduled_at)
            .all()
        ):
            due = (
                post.scheduled_at
                if post.scheduled_at.tzinfo
                else post.scheduled_at.replace(tzinfo=UTC)
            )
            if post.id in on_server or now - due < LATE_AFTER:
                continue
            why = post.last_error or "the laptop was off, asleep or offline at that time"
            late.append((post.id, post.title, due, why))
    return late


def _record_claim(session, post_id: str) -> None:
    """Remember which program is posting this post right now, and since when."""
    claim = session.get(PostClaim, post_id) or PostClaim(post_id=post_id)
    claim.pid = os.getpid()
    claim.claimed_at = datetime.now(UTC)
    session.merge(claim)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_stuck(session, post: ScheduledPost, now: datetime) -> bool:
    """True for a 'publishing' post that nobody is working on any more.

    A post that another program (the dashboard's worker next to Autopilot, say) is uploading
    right now is NOT stuck, even if it was due hours ago: putting it back in the queue would
    post it twice.
    """
    claim = session.get(PostClaim, post.id)
    if claim is None:  # claimed by an older AutoReel: judge by the time it was due
        return now - _as_utc(post.scheduled_at) > STALE_AFTER
    if now - _as_utc(claim.claimed_at) > CLAIM_TIMEOUT:
        return True
    if claim.pid == os.getpid():
        return False  # this program: one post at a time, so it is still on it
    from autoreel.media.locks import pid_alive

    return not pid_alive(claim.pid)  # that program was closed half-way


def recover_stale(now: datetime | None = None) -> int:
    """Posts stuck in 'publishing' (laptop closed mid-way) go back to the queue."""
    now = now or datetime.now(UTC)
    count = 0
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHING).all():
            if is_stuck(session, post, now):
                post.status = PostStatus.SCHEDULED
                post.scheduled_at = now
                post.last_error = "Interrupted earlier; trying again."
                count += 1
    return count


def run_due(
    client,
    ig_id: str,
    url_provider: Callable = public_urls_for,
    on_start: Callable[[str], None] | None = None,
    account_key: str | None = None,
    **kwargs,
) -> list[PublishResult]:
    """Publish every post whose time has come (of one account, if given), one at a time."""
    recover_stale()
    results = []
    for pid in due_posts(account_key=account_key):
        reason = waiting_for_part(pid)
        if reason:  # keep it in the queue; it goes out right after the earlier part
            _update(pid, last_error=reason)
            continue
        if on_start:
            with session_scope() as session:
                on_start(session.get(ScheduledPost, pid).title)
        results.append(publish_post(pid, client, ig_id, url_provider, **kwargs))
    return results


def dry_run_report(now: datetime | None = None) -> list[PublishResult]:
    """Check due posts without contacting Instagram or changing anything."""
    results = []
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.status == PostStatus.SCHEDULED,
                ScheduledPost.scheduled_at <= (now or datetime.now(UTC)),
            )
            .all()
        )
        session.expunge_all()
    for post in posts:
        problems = []
        if not Path(post.video_path).exists():
            problems.append("video file missing")
        meta = get_post(post.clip_id)
        if meta is None:
            problems.append("no caption")
        elif len(final_caption(meta)) > 2200:
            problems.append("caption too long")
        status = "failed" if problems else "dry-run"
        results.append(
            PublishResult(post.id, post.title, status, "; ".join(problems) or "would be posted now")
        )
    return results


# ---------------------------------------------------------------------- YouTube
def youtube_text(post_id: str, settings: Settings | None = None) -> tuple[str, str, list[str]]:
    """(title, description, tags) for a YouTube upload, from the same caption text.

    The description links the previous part when it is already on YouTube.
    """
    from autoreel.publish.youtube import tags_from, video_description, video_title

    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        clip_id, title, video_id = post.clip_id, post.title, post.video_id
    meta = get_post(clip_id)
    caption = final_caption(meta) if meta else ""
    series = get_series(video_id)
    previous, _clip = previous_part_post(clip_id)
    lines = [caption]
    if previous is not None and previous.permalink:
        lines.append(f"Previous part: {previous.permalink}")
    extra_tags = [series.name] if series else []
    return (
        video_title(title),
        video_description("\n\n".join(x for x in lines if x)),
        tags_from(caption, extra_tags),
    )


def publish_youtube_post(
    post_id: str,
    client,
    account,
    settings: Settings | None = None,
    sleep=time.sleep,
) -> PublishResult:
    """Upload one post to a YouTube channel (no tunnel, Story or comment needed)."""
    from autoreel.publish.youtube import YouTubeError, video_url

    settings = settings or get_settings()
    with session_scope() as session:
        claimed = (
            session.query(ScheduledPost)
            .filter_by(id=post_id, status=PostStatus.SCHEDULED)
            .update(
                {
                    ScheduledPost.status: PostStatus.PUBLISHING,
                    ScheduledPost.attempts: ScheduledPost.attempts + 1,
                },
                synchronize_session=False,
            )
        )
        post = session.get(ScheduledPost, post_id)
        title = post.title if post else ""
        if not claimed:
            return PublishResult(post_id, title, "skipped", "already being handled")
        _record_claim(session, post_id)
        from autoreel.relay.handover import is_on_server

        if is_on_server(session, post_id):
            session.rollback()
            return PublishResult(post_id, title, "skipped", "the cloud server posts this one")
        session.refresh(post)
        clip_id, path, attempts = post.clip_id, Path(post.video_path), post.attempts - 1

    try:
        if not post_video_ready(path) or clip_render_outdated(clip_id, path):
            from autoreel.render.service import render_clip_now

            path = render_clip_now(clip_id, settings)
            _update(post_id, video_path=str(path))
        meta = get_post(clip_id)
        if meta is None or not meta.caption.strip():
            raise InstagramError("This part has no caption text. Write one before posting.")
        yt_title, description, tags = youtube_text(post_id, settings)
        video_id = client.upload(
            path,
            yt_title,
            description,
            tags,
            privacy=account.youtube_privacy(settings),
            category_id=settings.youtube_category_id,
            language=account.language,
            sleep=sleep,
        )
        permalink = video_url(video_id)
        _update(
            post_id,
            status=PostStatus.PUBLISHED,
            media_id=video_id,
            permalink=permalink,
            published_at=datetime.now(UTC),
            caption=description,
            last_error=None,
        )
        note = None
        try:
            cover = make_cover(clip_id, settings=settings)
            note = (
                "thumbnail set"
                if client.set_thumbnail(video_id, cover)
                else "thumbnail not set (verify the channel by phone to allow custom thumbnails)"
            )
        except (MediaError, OSError, YouTubeError) as exc:
            note = f"thumbnail not set ({exc})"
        privacy = account.youtube_privacy(settings)
        if privacy != "public":
            note = f"{note}; uploaded as {privacy}" if note else f"uploaded as {privacy}"
        return PublishResult(post_id, title, "published", "Posted!", permalink, note, None)
    except Exception as exc:
        transient = getattr(exc, "transient", False) or not isinstance(
            exc, (InstagramError, YouTubeError)
        )
        message = str(exc)[:1000]
        limit = TUNNEL_ATTEMPTS if isinstance(exc, TunnelError) else MAX_ATTEMPTS
        if transient and attempts + 1 < limit:
            _update(
                post_id,
                status=PostStatus.SCHEDULED,
                scheduled_at=datetime.now(UTC) + RETRY_DELAY * (attempts + 1),
                last_error=message,
            )
            return PublishResult(post_id, title, "retry", message)
        _update(post_id, status=PostStatus.FAILED, last_error=message)
        return PublishResult(post_id, title, "failed", message)


def run_due_youtube(
    client,
    account,
    on_start: Callable[[str], None] | None = None,
    settings: Settings | None = None,
    **kwargs,
) -> list[PublishResult]:
    """Upload every due post of one YouTube channel, one at a time, parts in order."""
    recover_stale()
    results = []
    for pid in due_posts(account_key=account.key):
        reason = waiting_for_part(pid)
        if reason:
            _update(pid, last_error=reason)
            continue
        if on_start:
            with session_scope() as session:
                on_start(session.get(ScheduledPost, pid).title)
        results.append(publish_youtube_post(pid, client, account, settings, **kwargs))
    return results


def retry_failed(now: datetime | None = None) -> list[str]:
    """Put every failed post back in the queue, due now, with a fresh count of tries.

    Parts still go out in order, so a series that was stuck behind a failed part moves again.
    """
    now = now or datetime.now(UTC)
    titles = []
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.FAILED).all():
            post.status = PostStatus.SCHEDULED
            post.scheduled_at = now
            post.attempts = 0
            post.last_error = "Trying again after it failed earlier."
            titles.append(post.title)
    return sorted(titles)


def restart_channel(account_key: str, now: datetime | None = None):
    """Post a whole channel again from Part 1 (you deleted its Reels on Instagram).

    Every part of every video on this channel goes back in the queue, in story order,
    at the channel's usual times from now on. Other channels are not touched.
    Returns (new times [(title, when)], titles whose original video file is gone).
    """
    from autoreel.models import Video
    from autoreel.publish.account import account_key_for_video
    from autoreel.publish.scheduler import rearrange_waiting

    now = now or datetime.now(UTC)
    missing: list[str] = []
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.status.in_(
                    [PostStatus.PUBLISHED, PostStatus.SCHEDULED, PostStatus.FAILED]
                )
            )
            .all()
        )
        for post in posts:
            if account_key_for_video(post.video_id) != account_key:
                continue
            video = session.get(Video, post.video_id)
            if post.status == PostStatus.PUBLISHED:
                if video is None or not Path(video.stored_path).exists():
                    missing.append(post.title)  # cannot be made again: leave it as posted
                    continue
                post.media_id = None
                post.permalink = None
                post.published_at = None
                post.container_id = None
                post.video_path = ""  # render again with the current settings
            post.status = PostStatus.SCHEDULED
            post.attempts = 0
            post.last_error = "Channel restarted from Part 1."
    times = rearrange_waiting(start_at=now, only_account=account_key)
    return times, sorted(missing)
