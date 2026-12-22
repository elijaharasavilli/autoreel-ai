"""Publish page: accounts, the worker, adding clips to the queue, and the queue itself."""

from datetime import datetime

import streamlit as st

from autoreel.dashboard.common import WORKER_KEY, notify, runner, settings, start_task
from autoreel.dashboard.data import list_videos
from autoreel.dashboard.runner import tail
from autoreel.dashboard.view_overview import autopilot_alive
from autoreel.publish.account import connect, load_account
from autoreel.publish.instagram import InstagramError
from autoreel.publish.scheduler import (
    ScheduleError,
    as_local,
    cancel_post,
    list_queue,
    ready_clips,
    reschedule_post,
    schedule_clips,
)

STATUS_ICONS = {
    "published": "\u2705",
    "failed": "\u26a0\ufe0f",
    "cancelled": "\u274c",
    "publishing": "\u23eb",
}


def story_status(post_id: str) -> str | None:
    from autoreel.database import session_scope
    from autoreel.models import StoryPost

    with session_scope() as session:
        row = (
            session.query(StoryPost)
            .filter_by(post_id=post_id)
            .order_by(StoryPost.created_at.desc())
            .first()
        )
        if row is None:
            return None
        return "posted" if row.status == "published" else (row.error or "not posted")


# ---------------------------------------------------------------- the three boxes
def _accounts_box() -> None:
    from autoreel.publish.account import LANGUAGES, list_accounts

    st.subheader("1. Instagram accounts")
    accounts = list_accounts()
    for i, acc in enumerate(accounts):
        default = " (default)" if i == 0 else ""
        st.success(
            f"{acc.name}{default}: @{acc.username} · "
            f"{LANGUAGES.get(acc.language, acc.language)} videos · "
            f"posts at {acc.times(settings())} (max {acc.daily_max(settings())}/day)"
        )
    if accounts:
        st.caption(
            "Add more accounts with: python -m autoreel.cli account-add telugu "
            "--ig-id ID --language te"
        )
    else:
        st.info("Not connected yet. Paste your Instagram access token below.")
    token = st.text_input("Access token", type="password", help="Kept only on this computer.")
    account_id = st.text_input(
        "Instagram account ID (optional)",
        help="From Meta Business settings -> Accounts -> Instagram accounts.",
    )
    if token and st.button("Connect"):
        try:
            connected = connect(token, account_id or None)
            notify(f"\u2705 Connected to @{connected.username}")
            st.rerun()
        except InstagramError as exc:
            st.error(str(exc))


def _worker_box(has_account: bool) -> None:
    st.subheader("2. Automatic posting")
    st.caption(
        "Each account posts at its own times (see above). "
        "The worker (or Autopilot) must be running, or the cloud server set up."
    )
    worker = runner().get(WORKER_KEY)
    if worker and worker.running:
        st.success("Worker is running.")
        st.code(tail(worker.log_path, 8) or "Waiting for the next post...", language=None)
        if st.button("Stop worker"):
            runner().stop(WORKER_KEY)
            st.rerun()
    elif autopilot_alive():
        st.info("Autopilot is running and already posts on time, so no worker is needed.")
    elif st.button("Start worker", type="primary", disabled=not has_account):
        start_task(WORKER_KEY, "Publishing worker", ["worker"])
        st.rerun()


def _schedule_box() -> None:
    st.subheader("3. Add clips to the queue")
    videos = list_videos()
    if not videos:
        st.caption("No videos yet.")
        return
    names = {v.id: f"{v.filename} \u00b7 {v.created}" for v in videos}
    chosen = st.selectbox("Video", list(names), format_func=names.get, key="pub-video")
    ready = ready_clips(chosen)
    st.caption(
        f"{len(ready)} clip(s) ready (approved + caption written). "
        "Parts are rendered automatically shortly before they are posted."
    )
    if ready and st.button("Schedule ready clips at the next free times"):
        try:
            outcomes = schedule_clips(chosen)
            queued = sum(o.post_id is not None for o in outcomes)
            notify(f"\U0001f4c5 {queued} clip(s) added to the queue")
            st.rerun()
        except ScheduleError as exc:
            st.error(str(exc))


# ---------------------------------------------------------------- one queue row per status
def _post_now(post_id: str) -> None:
    reschedule_post(post_id, datetime.now().astimezone())


def _scheduled_buttons(post) -> None:
    c1, c2 = st.columns(2)
    if c1.button("Cancel", key=f"cancel-{post.id}"):
        cancel_post(post.id)
        notify("Cancelled")
        st.rerun()
    if c2.button("Post at next check (within 1 min)", key=f"now-{post.id}"):
        _post_now(post.id)
        notify("Will be posted at the worker's next check")
        st.rerun()


def _take_down(post_id: str) -> None:
    from autoreel.publish.account import account_for_post, get_client
    from autoreel.publish.drafts import take_down

    try:
        client, _ = get_client(account=account_for_post(post_id))
        take_down(client, post_id)
        notify("Deleted on Instagram and saved as a draft")
    except InstagramError as exc:
        st.error(f"Could not delete: {exc}")


def _published_buttons(post) -> None:
    c1, c2 = st.columns(2)
    if c1.button("Post again (I deleted it on Instagram)", key=f"repost-{post.id}"):
        from autoreel.publish.queue_fix import repost

        repost(post.id)
        notify("Back in the queue: it will be rendered again and posted")
        st.rerun()
    sure = c2.checkbox("Sure?", key=f"td-ok-{post.id}")
    if c2.button("Take off Instagram, keep as draft", key=f"td-{post.id}", disabled=not sure):
        _take_down(post.id)
        st.rerun()


def _draft_buttons(post) -> None:
    from autoreel.publish.drafts import drop_draft, post_draft

    st.caption(
        "Draft: edit its caption on Videos & clips, then post it again. "
        "Later parts of the series wait for it."
    )
    c1, c2 = st.columns(2)
    if c1.button("Post again now", key=f"pd-{post.id}"):
        post_draft(post.id)
        notify("Posting again within a few minutes")
        st.rerun()
    if c2.button("Remove draft (series goes on)", key=f"dd-{post.id}"):
        drop_draft(post.id)
        st.rerun()


def _retry_button(post) -> None:
    if st.button("Try again", key=f"retry-{post.id}"):
        _post_now(post.id)
        st.rerun()


BUTTONS = {
    "scheduled": _scheduled_buttons,
    "published": _published_buttons,
    "draft": _draft_buttons,
    "failed": _retry_button,
    "cancelled": _retry_button,
}


def _queue_row(post, channel: str) -> None:
    when = as_local(post.published_at or post.scheduled_at)
    icon = STATUS_ICONS.get(post.status.value, "\U0001f4c5")
    with st.container(border=True):
        st.markdown(
            f"**{icon} {when:%a %d %b, %H:%M}** \u00b7 {post.title}  \n"
            + (f"channel: **{channel}** \u00b7 " if channel else "")
            + f"status: **{post.status.value.upper()}**"
        )
        if post.permalink:
            st.markdown(f"[Open on Instagram]({post.permalink})")
        story = story_status(post.id)
        if story:
            st.caption(f"Story: {story}")
        if post.last_error and post.status.value != "published":
            st.caption(f"Note: {post.last_error[:200]}")
        buttons = BUTTONS.get(post.status.value)
        if buttons:
            buttons(post)


def _queue() -> None:
    from autoreel.publish.account import list_accounts, post_account_keys

    st.subheader("Queue")
    posts = list_queue()
    if not posts:
        st.caption("Nothing scheduled yet.")
    channels = {a.key: f"{a.name} (@{a.username})" for a in list_accounts()}
    post_keys = post_account_keys() if len(channels) > 1 else {}
    for post in posts:
        _queue_row(post, channels.get(post_keys.get(post.video_id, ""), ""))


def page_publish() -> None:
    st.header("Publish to Instagram")
    account = load_account()
    with st.container(border=True):
        _accounts_box()
    with st.container(border=True):
        _worker_box(account is not None)
    with st.container(border=True):
        _schedule_box()
    _queue()
