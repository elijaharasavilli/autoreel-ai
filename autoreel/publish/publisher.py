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
from autoreel.publish.direct import NOTE, send_directly
from autoreel.publish.instagram import InstagramError, wait_until_ready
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
    note: str | None = None  # something you should know about how it was posted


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


_wait_until_ready = wait_until_ready  # older name


@dataclass
class _Claimed:
    clip_id: str
    path: Path
    attempts: int  # tries before this one


def _claim(post_id: str) -> tuple[str, _Claimed | PublishResult]:
    """Take the post in one step. Returns (title, what to post) or (title, why it is skipped)."""
    with session_scope() as session:
        # If another worker already took it, the update changes nothing: do nothing then.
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
            return title, PublishResult(post_id, title, "skipped", "already being handled")
        _record_claim(session, post_id)
        from autoreel.relay.handover import is_on_server

        if is_on_server(session, post_id):  # the cloud server posts this one
            session.rollback()
            return title, PublishResult(
                post_id, title, "skipped", "the cloud server posts this one"
            )
        session.refresh(post)
        return title, _Claimed(post.clip_id, Path(post.video_path), post.attempts - 1)


def _fresh_video(post_id: str, job: _Claimed, settings: Settings) -> Path:
    """The rendered file, made again first if it is missing or out of date."""
    path = job.path
    if not post_video_ready(path) or clip_render_outdated(job.clip_id, path):
        from autoreel.render.service import render_clip_now

        path = render_clip_now(job.clip_id, settings)  # (re)render with the current settings
        _update(post_id, video_path=str(path))
    return path


def _caption_meta(clip_id: str, what: str = "clip"):
    meta = get_post(clip_id)
    if meta is None or not meta.caption.strip():
        raise InstagramError(f"This {what} has no caption text. Write one before posting.")
    return meta


def _mark_published(post_id: str, media_id: str, permalink: str | None, **fields) -> None:
    _update(
        post_id,
        status=PostStatus.PUBLISHED,
        media_id=media_id,
        permalink=permalink,
        published_at=datetime.now(UTC),
        last_error=None,
        **fields,
    )


def _after_error(
    post_id: str, title: str, exc: Exception, attempts: int, real_errors: tuple
) -> PublishResult:
    """Decide: try again later, or give up.

    Errors of the types in real_errors are real problems (unless marked transient);
    anything else, like a lost connection, is worth another try.
    """
    transient = getattr(exc, "transient", False) or not isinstance(exc, real_errors)
    processing = getattr(exc, "processing", False)
    if processing and attempts > 0:
        transient = False  # Instagram refused the same video twice: needs a look
    message = str(exc)[:1000]
    limit = TUNNEL_ATTEMPTS if isinstance(exc, TunnelError) else MAX_ATTEMPTS
    if not (transient and attempts + 1 < limit):
        _update(post_id, status=PostStatus.FAILED, last_error=message)
        return PublishResult(post_id, title, "failed", message)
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


# ---------------------------------------------------------------------- Instagram
@dataclass
class _Upload:
    """What goes up to Instagram for one post, and how to wait for it."""

    path: Path
    caption: str
    cover: Path | None = None
    story_file: Path | None = None
    story_note: str | None = None
    note: str | None = None


def _prepare_upload(post_id: str, job: _Claimed, title: str, client, ig_id: str, settings):
    path = _fresh_video(post_id, job, settings)
    caption = final_caption(_caption_meta(job.clip_id))
    used, total = client.publishing_limit(ig_id)
    if used >= total:
        raise InstagramError(f"Daily Instagram limit reached ({used}/{total}).", transient=True)
    upload = _Upload(path, caption)
    try:
        upload.cover = make_cover(job.clip_id, settings=settings)  # fresh cover, current text
    except (MediaError, OSError) as exc:
        log.warning("No cover for %s: %s", title, exc)
    if settings.publish_also_story:
        try:
            upload.story_file = prepare_story_video(path)
        except (MediaError, OSError) as exc:
            upload.story_note = f"not posted ({exc})"
    return upload


def _send_to_instagram(post_id, client, ig_id, upload: _Upload, url_provider, settings, wait):
    """Upload the Reel (and Story) through public links.

    Returns (Reel container, Story container).
    """
    files = [upload.path] + [f for f in (upload.cover, upload.story_file) if f]
    provider_kwargs = (
        {"cloudflared": settings.cloudflared_path} if url_provider is public_urls_for else {}
    )
    story_container = None
    with url_provider(files, **provider_kwargs) as urls:
        container_id = client.create_reel(
            ig_id,
            urls[0],
            upload.caption,
            settings.publish_share_to_feed,
            cover_url=urls[1] if upload.cover else None,
            thumb_offset_ms=1500,  # never the black first frame
        )
        _update(post_id, container_id=container_id, caption=upload.caption)
        wait(container_id)
        if upload.story_file:
            try:  # a Story problem must never stop the Reel
                story_container = client.create_story(ig_id, urls[-1])
                wait(story_container)
            except InstagramError as exc:
                story_container, upload.story_note = None, f"not posted ({exc})"
    return container_id, story_container


def _publish_story(post_id: str, client, ig_id: str, story_container, note: str | None):
    if story_container:
        try:
            story_media = client.publish(ig_id, story_container)
            _save_story(post_id, "published", media_id=story_media)
            note = "posted"
        except InstagramError as exc:
            note = f"not posted ({exc})"
    if note and note != "posted":
        _save_story(post_id, "failed", error=note[:1000])
    return note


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
    title, job = _claim(post_id)
    if isinstance(job, PublishResult):
        return job
    try:
        upload = _prepare_upload(post_id, job, title, client, ig_id, settings)

        def wait(container_id):
            wait_until_ready(client, container_id, sleep, poll_seconds, max_wait)

        try:
            container_id, story_container = _send_to_instagram(
                post_id, client, ig_id, upload, url_provider, settings, wait
            )
        except TunnelError as exc:
            container_id, story_container, upload.story_note = send_directly(
                client, ig_id, upload.path, upload.caption, settings.publish_share_to_feed,
                upload.story_file, wait, exc,
            )  # fmt: skip
            upload.note = NOTE
            _update(post_id, container_id=container_id, caption=upload.caption)
        media_id = client.publish(ig_id, container_id)
        try:
            permalink = client.media_info(media_id).get("permalink")
        except InstagramError:
            permalink = None
        _mark_published(post_id, media_id, permalink)
        story_note = _publish_story(post_id, client, ig_id, story_container, upload.story_note)
        comment_note = None
        if settings.publish_next_part_comment:
            comment_note = _comment_on_previous_part(client, post_id, job.clip_id)
        return PublishResult(
            post_id, title, "published", "Posted!", permalink, story_note, comment_note, upload.note
        )
    except Exception as exc:  # decide: try again later, or give up
        return _after_error(post_id, title, exc, job.attempts, (InstagramError,))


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


def channel_paused(account_key: str | None) -> bool:
    from autoreel.publish.account import get_account

    account = get_account(account_key) if account_key else None
    return bool(account and account.is_paused)


def hold_if_full(account_key: str | None) -> PublishResult | None:
    """The channel reached its limit for today: move what is left to the next days."""
    if not account_key:
        return None
    from autoreel.publish.limits import daily_limit, move_to_tomorrow, room_today

    if room_today(account_key) > 0:
        return None
    moved = move_to_tomorrow(account_key)
    limit = daily_limit(account_key)
    text = f"The limit of {limit} a day is reached. {len(moved)} waiting part(s) got new times"
    if moved:
        title, when = moved[0]
        text += f", the next one is {title} on {when:%a %d %b %H:%M}"
    return PublishResult("", "Daily limit", "held", text + ".")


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
    if channel_paused(account_key):
        return []
    results = []
    for pid in due_posts(account_key=account_key):
        held = hold_if_full(account_key)
        if held:
            results.append(held)
            break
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
