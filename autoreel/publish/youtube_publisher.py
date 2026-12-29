"""Upload due posts to YouTube channels (no tunnel, Story or comment needed).

Shares the claim, render and retry steps with the Instagram publisher.
"""

import time
from collections.abc import Callable

from autoreel.captions.service import final_caption, get_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.tools import MediaError
from autoreel.models import ScheduledPost
from autoreel.publish.instagram import InstagramError
from autoreel.render.cover import make_cover
from autoreel.series.service import get_series


def youtube_text(post_id: str, settings: Settings | None = None) -> tuple[str, str, list[str]]:
    """(title, description, tags) for a YouTube upload, from the same caption text.

    The description links the previous part when it is already on YouTube.
    """
    from autoreel.publish.publisher import previous_part_post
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


def _thumbnail_note(client, video_id: str, clip_id: str, settings: Settings) -> str:
    from autoreel.publish.youtube import YouTubeError

    try:
        cover = make_cover(clip_id, settings=settings)
        if client.set_thumbnail(video_id, cover):
            return "thumbnail set"
        return "thumbnail not set (verify the channel by phone to allow custom thumbnails)"
    except (MediaError, OSError, YouTubeError) as exc:
        return f"thumbnail not set ({exc})"


def publish_youtube_post(
    post_id: str,
    client,
    account,
    settings: Settings | None = None,
    sleep=time.sleep,
):
    """Upload one post to a YouTube channel (no tunnel, Story or comment needed)."""
    from autoreel.publish import publisher as pub
    from autoreel.publish.youtube import YouTubeError, video_url

    settings = settings or get_settings()
    title, job = pub._claim(post_id)
    if isinstance(job, pub.PublishResult):
        return job
    try:
        path = pub._fresh_video(post_id, job, settings)
        pub._caption_meta(job.clip_id, "part")
        yt_title, description, tags = youtube_text(post_id, settings)
        privacy = account.youtube_privacy(settings)
        video_id = client.upload(
            path,
            yt_title,
            description,
            tags,
            privacy=privacy,
            category_id=settings.youtube_category_id,
            language=account.language,
            sleep=sleep,
        )
        permalink = video_url(video_id)
        pub._mark_published(post_id, video_id, permalink, caption=description)
        note = _thumbnail_note(client, video_id, job.clip_id, settings)
        if privacy != "public":
            note = f"{note}; uploaded as {privacy}"
        return pub.PublishResult(post_id, title, "published", "Posted!", permalink, note, None)
    except Exception as exc:
        return pub._after_error(post_id, title, exc, job.attempts, (InstagramError, YouTubeError))


def run_due_youtube(
    client,
    account,
    on_start: Callable[[str], None] | None = None,
    settings: Settings | None = None,
    **kwargs,
):
    """Upload every due post of one YouTube channel, one at a time, parts in order."""
    from autoreel.publish import publisher as pub

    pub.recover_stale()
    if account.is_paused:
        return []
    results = []
    for pid in pub.due_posts(account_key=account.key):
        held = pub.hold_if_full(account.key)
        if held:
            results.append(held)
            break
        reason = pub.waiting_for_part(pid)
        if reason:
            pub._update(pid, last_error=reason)
            continue
        if on_start:
            with session_scope() as session:
                on_start(session.get(ScheduledPost, pid).title)
        results.append(publish_youtube_post(pid, client, account, settings, **kwargs))
    return results
