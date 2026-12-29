"""Laptop side of the cloud server.

Every few minutes (while the laptop is on) Autopilot:
1. sends the parts due in the next few days to the server: video, cover, Story copy,
   caption and time (rendering them first if needed),
2. tells the server about changes (new time, cancelled, edited caption),
3. reads results.json from the server and marks posts as published or failed here,
   so analytics, drafts and the "Part N is out" links keep working.

Posts on the server are never posted by the laptop too: a post belongs to one of them.
If the server can't be reached, nothing is lost: posts not handed over are still
posted by the laptop as before.
"""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import update

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    PostedComment,
    PostStatus,
    RelayJob,
    ScheduledPost,
    SeriesComment,
    StoryPost,
)

log = logging.getLogger(__name__)

ON_SERVER = ("sending", "sent", "pending", "waiting", "publishing")  # server is in charge


@dataclass
class HandoverResult:
    sent: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class SyncResult:
    published: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    server_time: str = ""


def relay_enabled(settings: Settings | None = None) -> bool:
    return bool((settings or get_settings()).relay_host.strip())


def posts_on_server() -> set[str]:
    """Posts the cloud server is in charge of (the laptop leaves them alone)."""
    with session_scope() as session:
        return {
            row.post_id
            for row in session.query(RelayJob)
            .filter(RelayJob.sent_state == "active", RelayJob.remote_status.in_(ON_SERVER))
            .all()
        }


def is_on_server(session, post_id: str) -> bool:
    row = session.get(RelayJob, post_id)
    return bool(row and row.sent_state == "active" and row.remote_status in ON_SERVER)


# ------------------------------------------------------------------ building a job
def _previous_part(session, post: ScheduledPost) -> ScheduledPost | None:
    clip = session.get(Clip, post.clip_id)
    if clip is None or clip.kind != "sequential" or not clip.part_number or clip.part_number < 2:
        return None
    from autoreel.series.service import previous_chain_clip

    previous = previous_chain_clip(session, clip)
    if previous is None:
        return None
    return (
        session.query(ScheduledPost)
        .filter(ScheduledPost.clip_id == previous.id, ScheduledPost.status != PostStatus.CANCELLED)
        .order_by(ScheduledPost.created_at.desc())
        .first()
    )


def _post_facts(post_id: str) -> tuple[dict | None, str]:
    """Title, time, series and the link to the previous part. Or (None, why it must wait)."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        clip = session.get(Clip, post.clip_id)
        after_job, comment_on, previous_url = None, None, None
        previous = _previous_part(session, post)
        if previous is not None:
            if previous.status == PostStatus.PUBLISHED and previous.media_id:
                comment_on, previous_url = previous.media_id, previous.permalink
            elif is_on_server(session, previous.id):
                after_job = session.get(RelayJob, previous.id).job_id
            else:
                return None, "waiting for the previous part"
        return {
            "title": post.title,
            "scheduled_at": post.scheduled_at,
            "video_id": post.video_id,
            "part": clip.part_number if clip else None,
            "clip_id": post.clip_id,
            "after_job": after_job,
            "comment_on": comment_on,
            "previous_url": previous_url,
        }, ""


def _youtube_payload(post_id: str, facts: dict, account, settings: Settings) -> dict:
    from autoreel.publish.youtube_publisher import youtube_text

    yt_title, description, tags = youtube_text(post_id, settings)
    return {
        "platform": "youtube",
        "yt_title": yt_title,
        "description": description,
        "tags": tags,
        "privacy": account.youtube_privacy(settings),
        "category_id": settings.youtube_category_id,
        "language": account.language,
        "after_job": facts["after_job"],
        "previous_url": facts["previous_url"],
    }


def _instagram_payload(facts: dict, meta, settings: Settings) -> dict:
    from autoreel.captions.service import final_caption
    from autoreel.publish.publisher import part_out_message

    part, comment_text = facts["part"], None
    if part and part > 1 and settings.publish_next_part_comment:
        comment_text = part_out_message(facts["video_id"], part)
    return {
        "caption": final_caption(meta),
        "after_job": facts["after_job"],
        "comment_on_media": facts["comment_on"],
        "comment_text": comment_text,
        "share_to_feed": settings.publish_share_to_feed,
    }


def _job_payload(post_id: str, settings: Settings) -> tuple[dict | None, str]:
    """The post as the server needs it (no files yet), or (None, why it must wait)."""
    from autoreel.captions.service import get_post
    from autoreel.publish.account import account_for_post, list_accounts

    facts, why = _post_facts(post_id)
    if facts is None:
        return None, why
    meta = get_post(facts["clip_id"])
    if meta is None or not meta.caption.strip():
        return None, "no caption yet"
    account = account_for_post(post_id, settings)
    if account is None:
        return None, "no account"
    many = len(list_accounts(settings)) > 1
    common = {
        "account": account.key,
        "label": account.name if many else "",
        "title": facts["title"],
        "scheduled_at": facts["scheduled_at"].astimezone(UTC).isoformat(),
        "series": facts["video_id"],
        "part": facts["part"],
    }
    if account.is_youtube:
        return {**common, **_youtube_payload(post_id, facts, account, settings)}, ""
    return {**common, **_instagram_payload(facts, meta, settings)}, ""


def _hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _claim(post_id: str, job_id: str) -> bool:
    """Atomically mark the post as the server's, only if it is still waiting here.

    The first statement is a write, so the laptop's own publisher (which claims
    posts the same way) can never take the same post at the same moment.
    """
    with session_scope() as session:
        claimed = session.execute(
            update(ScheduledPost)
            .where(ScheduledPost.id == post_id, ScheduledPost.status == PostStatus.SCHEDULED)
            .values(attempts=ScheduledPost.attempts)
        ).rowcount
        if not claimed:
            return False
        row = session.get(RelayJob, post_id) or RelayJob(post_id=post_id)
        row.job_id, row.revision, row.sent_state = job_id, 0, "active"
        row.remote_status, row.remote_message, row.sent_hash = "sending", None, ""
        session.merge(row)
    return True


def _release(post_id: str, error: str) -> None:
    """Upload failed: the laptop may post it after all."""
    with session_scope() as session:
        row = session.get(RelayJob, post_id)
        if row is not None and row.remote_status == "sending":
            session.delete(row)
        post = session.get(ScheduledPost, post_id)
        if post is not None:
            post.last_error = f"Not sent to the cloud server yet: {error[:300]}"


def _files_for(post_id: str, settings: Settings) -> dict[str, Path]:
    """Rendered video (rendering it now if needed), cover and Story copy."""
    from autoreel.media.tools import MediaError
    from autoreel.publish.publisher import (
        clip_render_outdated,
        post_video_ready,
        prepare_story_video,
    )
    from autoreel.render.cover import make_cover

    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        clip_id, path = post.clip_id, Path(post.video_path or "")
    if not post_video_ready(path) or clip_render_outdated(clip_id, path):
        from autoreel.render.service import render_clip_now

        path = render_clip_now(clip_id, settings)
        with session_scope() as session:
            session.get(ScheduledPost, post_id).video_path = str(path)
    files = {"video": path}
    try:
        files["cover"] = make_cover(clip_id, settings=settings)
    except (MediaError, OSError) as exc:
        log.warning("No cover for %s: %s", post_id, exc)
    from autoreel.publish.account import account_for_post

    account = account_for_post(post_id, settings)
    if account is not None and account.is_youtube:
        return files  # YouTube: the video and its thumbnail only
    if settings.publish_also_story:
        try:
            files["story"] = prepare_story_video(path)
        except (MediaError, OSError) as exc:
            log.warning("No Story copy for %s: %s", post_id, exc)
    return files


REMOTE_NAMES = {"video": "video.mp4", "cover": "cover.jpg", "story": "story.mp4"}


def _send(transport, job_id: str, revision: int, payload: dict, state: str = "active") -> None:
    job = {"job_id": job_id, "revision": revision, "state": state, **payload}
    transport.put_text(
        json.dumps(job, ensure_ascii=False, indent=1), f"incoming/{job_id}.r{revision}.json"
    )


# ------------------------------------------------------------------ handover
def _send_cancellations(transport, result: HandoverResult) -> None:
    """Posts changed here after they were sent (cancelled, turned into drafts): tell the server."""
    with session_scope() as session:
        stale = []
        for row in session.query(RelayJob).filter(RelayJob.sent_state == "active").all():
            post = session.get(ScheduledPost, row.post_id)
            if row.remote_status not in ON_SERVER:
                continue
            if post is None or post.status in (PostStatus.CANCELLED, PostStatus.DRAFT):
                stale.append((row.post_id, row.job_id, row.revision, post.title if post else ""))
    for post_id, job_id, revision, title in stale:
        try:
            _send(transport, job_id, revision + 1, {"title": title}, state="cancelled")
        except Exception as exc:
            result.errors.append(f"{title}: {exc}")
            continue
        with session_scope() as session:
            row = session.get(RelayJob, post_id)
            row.revision, row.sent_state, row.remote_status = revision + 1, "cancelled", "cancelled"
        result.cancelled.append(title)


def _candidates(window_end: datetime) -> list[tuple[str, str]]:
    """Posts due soon, and posts already on the server (they may have changed)."""
    with session_scope() as session:
        return [
            (p.id, p.title)
            for p in session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED)
            .order_by(ScheduledPost.scheduled_at)
            .all()
            if p.scheduled_at <= window_end or is_on_server(session, p.id)
        ]


def _known_job(post_id: str, digest: str) -> tuple[bool, str, int, bool]:
    """(already on the server?, job id, revision, unchanged since it was sent?)"""
    with session_scope() as session:
        row = session.get(RelayJob, post_id)
        known = row is not None and row.sent_state == "active" and row.remote_status in ON_SERVER
        if not known:
            return False, "", 0, False
        return True, row.job_id, row.revision, row.sent_hash == digest


def _send_new(transport, post_id: str, payload: dict, settings, files_for) -> str | None:
    """Upload the files and the job. Returns the new job id, or None if the laptop has it."""
    job_id = uuid.uuid4().hex
    if not _claim(post_id, job_id):
        return None  # the laptop is posting it right now
    files = files_for(post_id, settings)
    for kind, path in files.items():
        transport.put(Path(path), f"files/{job_id}/{REMOTE_NAMES[kind]}")
    _send(transport, job_id, 0, {**payload, "files": {k: REMOTE_NAMES[k] for k in files}})
    return job_id


def _remember_sent(post_id: str, revision: int, digest: str, payload: dict) -> None:
    with session_scope() as session:
        row = session.get(RelayJob, post_id)
        row.revision, row.sent_hash = revision, digest
        row.sent_scheduled_at = payload["scheduled_at"] and datetime.fromisoformat(
            payload["scheduled_at"]
        )
        row.remote_status = "sent" if row.remote_status == "sending" else row.remote_status


def _hand_over_one(post_id, title, transport, settings, files_for, result) -> None:
    payload, why = _job_payload(post_id, settings)
    if payload is None:
        result.waiting.append(f"{title} ({why})")
        return
    digest = _hash(payload)
    known, job_id, revision, same = _known_job(post_id, digest)
    if known and same:
        return
    try:
        if known:  # already on the server: send the change only
            revision += 1
            _send(transport, job_id, revision, {**payload, "files": REMOTE_NAMES})
            result.updated.append(title)
        elif _send_new(transport, post_id, payload, settings, files_for) is None:
            return
        else:
            result.sent.append(title)
    except Exception as exc:  # network down, render failed...: try again next round
        log.warning("Could not hand over %s: %s", title, exc)
        result.errors.append(f"{title}: {exc}")
        if not known:
            _release(post_id, str(exc))
        return
    _remember_sent(post_id, revision, digest, payload)


def handover(
    settings: Settings | None = None, transport=None, now: datetime | None = None, files_for=None
) -> HandoverResult:
    """Send posts due soon to the server, and any changes to posts already there."""
    settings = settings or get_settings()
    if transport is None:
        from autoreel.relay.transport import transport_from_settings

        transport = transport_from_settings(settings)
    files_for = files_for or _files_for
    now = now or datetime.now(UTC)
    result = HandoverResult()
    _send_cancellations(transport, result)
    window_end = now + timedelta(hours=settings.relay_handover_hours)
    for post_id, title in _candidates(window_end):
        _hand_over_one(post_id, title, transport, settings, files_for, result)
    return result


# ------------------------------------------------------------------ results
def _apply_result(session, row, info: dict, result: SyncResult) -> ScheduledPost | None:
    """Update one post from the server's answer. Returns the post if it was just published."""
    status = info.get("status", "")
    post = session.get(ScheduledPost, row.post_id)
    row.remote_message = info.get("message")
    waiting_here = post is not None and post.status == PostStatus.SCHEDULED
    if status == "published":
        row.remote_status = "published"
        if post is not None and post.status != PostStatus.PUBLISHED:
            _mark_published(session, post, info)
            result.published.append(post.title)
            return post
    elif status == "failed":
        row.remote_status = "failed"
        if waiting_here:
            post.status = PostStatus.FAILED
            post.last_error = f"Cloud server: {info.get('message', '')}"[:1000]
            result.failed.append(post.title)
    elif status == "cancelled":
        row.remote_status = "cancelled"
    elif status in ON_SERVER:
        row.remote_status = status
        if waiting_here:
            post.last_error = info.get("message") or None
    return None


def _already_known(row, info: dict) -> bool:
    if row is None or row.remote_status in ("published",):
        return True
    # a failure already recorded: don't undo a retry (retry-failed) with an old result
    return row.remote_status == "failed" and info.get("status") == "failed"


def sync_results(settings: Settings | None = None, transport=None) -> SyncResult:
    """Read what the server did and update the posts here (silently: the server
    already sent the Telegram messages)."""
    settings = settings or get_settings()
    if transport is None:
        from autoreel.relay.transport import transport_from_settings

        transport = transport_from_settings(settings)
    text = transport.get_text("results.json")
    result = SyncResult()
    if not text:
        return result
    data = json.loads(text)
    result.server_time = data.get("updated_at", "")
    with session_scope() as session:
        rows = {r.job_id: r for r in session.query(RelayJob).all()}
        newly_published = []
        for job_id, info in data.get("jobs", {}).items():
            row = rows.get(job_id)
            if _already_known(row, info):
                continue
            post = _apply_result(session, row, info, result)
            if post is not None:
                newly_published.append((post, info))
        session.flush()  # every new media id is known before linking the comments
        for post, info in newly_published:
            _record_comment(session, post, info)
    from autoreel.automation.state import update_state

    update_state(settings, relay_last_sync=datetime.now(UTC).isoformat())
    return result


def _mark_published(session, post: ScheduledPost, info: dict) -> None:
    published_at = info.get("published_at")
    post.status = PostStatus.PUBLISHED
    post.media_id = info.get("media_id")
    post.permalink = info.get("permalink")
    post.published_at = datetime.fromisoformat(published_at) if published_at else datetime.now(UTC)
    post.last_error = None
    story = info.get("story")
    if story == "posted" or info.get("story_media_id"):
        session.add(
            StoryPost(post_id=post.id, status="published", media_id=info.get("story_media_id"))
        )
    elif story:
        session.add(StoryPost(post_id=post.id, status="failed", error=str(story)[:1000]))


def _record_comment(session, post: ScheduledPost, info: dict) -> None:
    if info.get("comment_on_media"):
        previous = session.query(ScheduledPost).filter_by(media_id=info["comment_on_media"]).first()
        posted = bool(info.get("comment_id"))
        if previous is not None:
            session.add(
                SeriesComment(
                    post_id=post.id,
                    on_post_id=previous.id,
                    status="posted" if posted else "failed",
                    error=None if posted else info.get("comment"),
                )
            )
        if posted:
            session.add(
                PostedComment(
                    post_id=post.id,
                    on_media_id=info["comment_on_media"],
                    comment_id=info["comment_id"],
                )
            )


# ------------------------------------------------------------------ setup and status
def server_config(settings: Settings) -> dict:
    """What the server needs to post: accounts and tokens, Telegram. Sent over SSH only."""
    from autoreel.automation.state import is_paused
    from autoreel.automation.telegram import saved_chat_id
    from autoreel.publish.account import list_accounts
    from autoreel.publish.limits import laptop_posts

    accounts = list_accounts(settings)
    return {
        "paused": is_paused(settings),
        "api_version": settings.instagram_api_version,
        "also_story": settings.publish_also_story,
        "cloudflared": "cloudflared",
        "utc_offset_minutes": int(datetime.now().astimezone().utcoffset().total_seconds() // 60),
        "laptop_posts": laptop_posts(settings),
        "accounts": {
            a.key: {
                "platform": a.platform,
                "user_id": a.user_id,
                "username": a.username,
                "access_token": a.access_token,
                "host": a.host,
                "label": a.name,
                "max_per_day": a.daily_max(settings),
                "paused": a.is_paused,
            }
            for a in accounts
        },
        "youtube": {
            "client_id": settings.youtube_client_id,
            "client_secret": settings.youtube_client_secret,
        },
        "telegram": {
            "token": settings.telegram_bot_token,
            "chat_id": saved_chat_id(settings) or "",
        },
    }


def push_config(settings: Settings | None = None, transport=None) -> None:
    settings = settings or get_settings()
    if transport is None:
        from autoreel.relay.transport import transport_from_settings

        transport = transport_from_settings(settings)
    config = server_config(settings)
    transport.put_text(json.dumps(config, indent=1), "config.json", private=True)
    from autoreel.automation.state import update_state

    update_state(settings, relay_config=_hash(config))


def push_config_if_changed(settings: Settings | None = None, transport=None) -> bool:
    """Limits, paused channels and today's laptop posts reach the server by themselves."""
    from autoreel.automation.state import load_state

    settings = settings or get_settings()
    if load_state(settings).get("relay_config") == _hash(server_config(settings)):
        return False
    push_config(settings, transport)
    return True


def relay_status_line(settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    if not relay_enabled(settings):
        return ""
    from autoreel.automation.state import load_state
    from autoreel.publish.scheduler import as_local

    count = len(posts_on_server())
    last = load_state(settings).get("relay_last_sync")
    when = f"last check {as_local(datetime.fromisoformat(last)):%a %H:%M}" if last else "not yet"
    return f"Cloud server: {count} post(s) waiting there ({when})"


def push_pause_state(settings: Settings) -> str:
    """/pause and /resume also reach the server (if it is set up and reachable)."""
    if not relay_enabled(settings):
        return ""
    try:
        push_config(settings)
        return " The cloud server was told too."
    except Exception as exc:
        return f" (Could not reach the cloud server: {exc})"
