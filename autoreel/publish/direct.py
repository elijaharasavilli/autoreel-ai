"""Plan B when the public link does not work: send the video file itself to Instagram.

Used only after the link failed, because Instagram takes a cover picture only by link.
A Reel sent this way shows a frame of the video as its cover.
"""

import logging
from collections.abc import Callable
from pathlib import Path

from autoreel.publish.instagram import InstagramError
from autoreel.publish.tunnel import TunnelError

log = logging.getLogger(__name__)

NOTE = "The public link was down, so the video was sent directly (cover = a frame of the video)."


def send_directly(
    client,
    ig_id: str,
    video: Path,
    caption: str,
    share_to_feed: bool,
    story: Path | None,
    wait: Callable[[str], None],
    link_error: TunnelError,
) -> tuple[str, str | None, str | None]:
    """Returns (Reel container, Story container, Story note).

    If this does not work either, the link error is raised, so the post is tried again
    later like before.
    """
    if not getattr(client, "can_upload_files", False):
        raise link_error
    log.warning("Public link failed (%s): sending the file directly", link_error)
    try:
        reel = client.create_upload(ig_id, "REELS", caption, share_to_feed, thumb_offset_ms=1500)
        client.upload_file(reel, video)
        wait(reel)
    except InstagramError as exc:
        raise TunnelError(f"{link_error} Sending the file directly failed too: {exc}") from exc
    if not story:
        return reel, None, None
    try:  # a Story problem never stops the Reel
        container = client.create_upload(ig_id, "STORIES")
        client.upload_file(container, story)
        wait(container)
    except InstagramError as exc:
        return reel, None, f"not posted ({exc})"
    return reel, container, None
