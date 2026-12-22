"""Videos & clips page: one video's settings, the four steps, and a card per clip."""

from pathlib import Path

import streamlit as st

from autoreel.captions.service import final_caption, posts_for_clips, save_post_edit
from autoreel.dashboard.common import (
    MODE_HELP,
    account_label,
    fmt_time,
    notify,
    runner,
    settings,
    start_task,
)
from autoreel.dashboard.data import (
    VideoRow,
    latest_renders,
    list_videos,
    set_all_clip_status,
    set_clip_status,
    update_clip_text,
)
from autoreel.dashboard.runner import tail
from autoreel.media.deletion import DeleteError, delete_video
from autoreel.media.video_options import detect_and_save, set_own_subtitles, subtitle_status
from autoreel.models import ClipStatus
from autoreel.planning.service import latest_plan_clips
from autoreel.series.service import get_series, set_series

LANGUAGE_NAMES = {"auto": "Detect", "en": "English", "te": "Telugu", "hi": "Hindi"}


# ---------------------------------------------------------------- background task
def task_panel(video: VideoRow) -> bool:
    """Show the background task for this video. Returns True while it runs."""
    task = runner().get(video.id)
    if task is None:
        if video.status == "failed" and video.error:
            st.error(f"Last step failed: {video.error}")
        return False
    if task.running:
        live_task_log(video.id)
        return True
    if task.exit_code == 0:
        st.success(f"Finished: {task.name}")
    else:
        st.error(f"{task.name} stopped with an error (code {task.exit_code}).")
    with st.expander("Show log"):
        st.code(tail(task.log_path), language=None)
    return False


@st.fragment(run_every=3)
def live_task_log(video_id: str) -> None:
    """Only this box refreshes every 3 seconds, so clicks elsewhere are never lost."""
    task = runner().get(video_id)
    if task is None or not task.running:
        st.rerun(scope="app")  # task finished: refresh the whole page once
        return
    with st.status(f"Running: {task.name}...", expanded=True):
        st.code(tail(task.log_path) or "Starting...", language=None)
        if st.button("Stop", key=f"stop-{video_id}"):
            runner().stop(video_id)
            st.rerun(scope="app")


# ---------------------------------------------------------------- the four steps
def _step_process(video: VideoRow, busy: bool) -> None:
    st.subheader("1. Transcribe + plan")
    language = st.selectbox(
        "Language", list(LANGUAGE_NAMES), key=f"lang-{video.id}", format_func=LANGUAGE_NAMES.get
    )
    if st.button("Run", key=f"process-{video.id}", disabled=busy, type="primary"):
        start_task(video.id, "Transcribe + plan", ["process", video.id, "--language", language])
        st.rerun()


def _lengths(video: VideoRow) -> tuple[int, int, int]:
    cfg = settings()
    lo, hi = st.slider(
        "Clip length (seconds)",
        10,
        180,
        (int(cfg.clip_min_seconds), int(cfg.clip_max_seconds)),
        key=f"len-{video.id}",
    )
    if hi <= lo:
        return lo, lo, hi
    preferred = st.slider(
        "Preferred length",
        lo,
        hi,
        int(min(max(cfg.clip_preferred_seconds, lo), hi)),
        key=f"pref-{video.id}",
    )
    return lo, preferred, hi


def _step_plan(video: VideoRow, busy: bool) -> None:
    st.subheader("2. Re-plan")
    mode = st.selectbox(
        "Mode",
        list(MODE_HELP),
        format_func=MODE_HELP.get,
        key=f"mode-{video.id}",
        index=list(MODE_HELP).index(video.mode) if video.mode in MODE_HELP else 0,
    )
    lo, preferred, hi = _lengths(video)
    split = st.selectbox(
        "How to split story parts",
        ["suspense", "topic"],
        index=0 if settings().split_style == "suspense" else 1,
        format_func={
            "suspense": "End on cliffhangers (suspense)",
            "topic": "Calm breaks (topic change)",
        }.get,
        key=f"split-{video.id}",
    )
    no_llm = st.checkbox("Skip AI titles (faster)", key=f"nollm-{video.id}")
    if st.button("Plan again", key=f"plan-{video.id}", disabled=busy):
        args = [
            "plan",
            video.id,
            "--mode",
            mode,
            "--min",
            str(lo),
            "--preferred",
            str(preferred),
            "--max",
            str(hi),
            "--split",
            split,
        ] + (["--no-llm"] if no_llm else [])
        start_task(video.id, "Plan clips", args)
        st.rerun()


def _step_render(video: VideoRow, busy: bool) -> None:
    st.subheader("3. Render")
    layout = st.selectbox("Layout", ["blur", "crop", "fit"], key=f"layout-{video.id}")
    theme = st.selectbox("Subtitles", ["bold", "boxed", "minimal", "none"], key=f"theme-{video.id}")
    render_all = st.checkbox("Render all clips (not only approved)", key=f"all-{video.id}")
    if st.button("Render", key=f"render-{video.id}", disabled=busy):
        args = ["render", video.id, "--layout", layout, "--theme", theme] + (
            ["--all"] if render_all else []
        )
        start_task(video.id, "Render clips", args)
        st.rerun()


def _step_captions(video: VideoRow, busy: bool) -> None:
    st.subheader("4. Captions")
    st.caption("Instagram caption, hashtags and cover text for each clip.")
    flags = [
        ("--all", st.checkbox("All clips (not only approved)", key=f"capall-{video.id}")),
        ("--no-llm", st.checkbox("Simple captions (no AI)", key=f"capllm-{video.id}")),
        ("--force", st.checkbox("Rewrite existing (keeps your edits)", key=f"capredo-{video.id}")),
    ]
    if st.button("Write captions", key=f"captions-{video.id}", disabled=busy):
        start_task(
            video.id, "Write captions", ["captions", video.id] + [f for f, on in flags if on]
        )
        st.rerun()


def actions(video: VideoRow, busy: bool) -> None:
    for column, step in zip(
        st.columns(4), (_step_process, _step_plan, _step_render, _step_captions), strict=True
    ):
        with column:
            step(video, busy)


# ---------------------------------------------------------------- clip cards
def _clip_label(clip) -> str:
    label = f"Part {clip.part_number}" if clip.kind == "sequential" else f"Top {clip.rank}"
    if clip.kind == "sequential" and (card_series := get_series(clip.video_id)):
        label = f"{card_series.name} \u2022 Part {clip.part_number}"
    return label


def _status_buttons(clip, title: str, hook: str) -> None:
    b1, b2, b3, b4 = st.columns(4)
    changes = [
        (b1, "Approve", f"ok-{clip.id}", ClipStatus.APPROVED, f"\u2705 Approved: {clip.title}"),
        (b2, "Reject", f"no-{clip.id}", ClipStatus.REJECTED, f"\u274c Rejected: {clip.title}"),
        (
            b3,
            "Undo",
            f"undo-{clip.id}",
            ClipStatus.PROPOSED,
            f"\u21a9 Back to waiting: {clip.title}",
        ),
    ]
    for column, label, key, status, message in changes:
        if column.button(label, key=key, type="primary" if label == "Approve" else "secondary"):
            set_clip_status(clip.id, status)
            notify(message)
            st.rerun()
    if (title, hook) != (clip.title, clip.hook) and b4.button("Save text", key=f"save-{clip.id}"):
        update_clip_text(clip.id, title, hook)
        notify("\U0001f4be Saved your text")
        st.rerun()


def _caption_editor(clip, post) -> None:
    with st.expander(
        "\U0001f4f1 Instagram caption" + (" (ready)" if post else " (not written yet)")
    ):
        if post is None:
            st.caption("Use step 4 'Write captions' above, or write your own here.")
        for flag in post.review_flags if post else []:
            st.warning(f"Please check: {flag}")
        cap = st.text_area(
            "Caption", post.caption if post else "", key=f"cap-{clip.id}", height=100
        )
        tags = st.text_input(
            "Hashtags (separate with spaces)",
            " ".join(post.hashtags) if post else "",
            key=f"tags-{clip.id}",
        )
        cta = st.text_input(
            "Call to action",
            post.call_to_action if post else settings().caption_call_to_action,
            key=f"cta-{clip.id}",
        )
        cover = st.text_input(
            "Cover text", post.thumbnail_text if post else "", key=f"cover-{clip.id}"
        )
        if st.button("Save caption", key=f"savecap-{clip.id}"):
            if not cap.strip():
                st.warning("Write some caption text first (or use step 4).")
            else:
                save_post_edit(clip.id, cap, tags.split(), cover, cta)
                notify("\U0001f4be Caption saved")
                st.rerun()
        if post:
            st.caption(f"Category: {post.category} | written by {post.generated_by}")
            st.code(final_caption(post), language=None)  # copy button included


def _clip_text(clip, post) -> None:
    icon = {"approved": "\u2705", "rejected": "\u274c"}.get(clip.status.value, "\u23f3")
    st.markdown(
        f"**{icon} {_clip_label(clip)}** \u00b7 {fmt_time(clip.start)}\u2013{fmt_time(clip.end)} "
        f"({clip.duration:.0f}s) \u00b7 score **{clip.engagement_score:.0f}** "
        f"\u00b7 status: **{clip.status.value.upper()}**"
    )
    title = st.text_input("Title", clip.title, key=f"title-{clip.id}")
    hook = st.text_input("Hook (shown at the top)", clip.hook, key=f"hook-{clip.id}")
    st.caption(f"Topic: {clip.topic}  |  {clip.summary}")
    if clip.quality_flags:
        st.caption("Flags: " + ", ".join(clip.quality_flags))
    _status_buttons(clip, title, hook)
    with st.expander("Why this clip? / transcript"):
        for line in clip.explanation:
            st.write("- " + line)
        st.write(clip.transcript_text)
    _caption_editor(clip, post)


def _clip_media(clip, render) -> None:
    if not (render and Path(render.output_path).exists()):
        st.caption("Not rendered yet.")
        return
    cover = Path(render.output_path).with_suffix(".jpg")
    if cover.exists():
        st.image(str(cover), caption="Cover", width=160)
    st.video(render.output_path)
    with open(render.output_path, "rb") as f:
        st.download_button(
            "Download MP4",
            f,
            file_name=Path(render.output_path).name,
            mime="video/mp4",
            key=f"dl-{clip.id}",
        )


def _clip_filter(video: VideoRow, plan, clips):
    counts = {s: sum(c.status == s for c in clips) for s in ClipStatus}
    st.subheader(f"Clips ({len(clips)})")
    st.caption(
        f"Mode: {plan.mode.value} | approved {counts[ClipStatus.APPROVED]}, "
        f"rejected {counts[ClipStatus.REJECTED]}, waiting {counts[ClipStatus.PROPOSED]}"
    )
    show = st.radio(
        "Show",
        ["All", "Waiting", "Approved", "Rejected"],
        horizontal=True,
        key=f"filter-{video.id}",
    )
    if st.button("Approve all waiting clips", key=f"approve-all-{video.id}"):
        waiting = [c.id for c in clips if c.status == ClipStatus.PROPOSED]
        set_all_clip_status(waiting, ClipStatus.APPROVED)
        notify(f"\u2705 Approved {len(waiting)} clips")
        st.rerun()
    return {
        "Waiting": ClipStatus.PROPOSED,
        "Approved": ClipStatus.APPROVED,
        "Rejected": ClipStatus.REJECTED,
    }.get(show)


def clip_cards(video: VideoRow) -> None:
    plan, clips = latest_plan_clips(video.id)
    if plan is None:
        st.info("No clips yet. Run step 1 above.")
        return
    renders = latest_renders(video.id)
    posts = posts_for_clips([c.id for c in clips])
    wanted = _clip_filter(video, plan, clips)
    order = {"sequential": 0, "highlight": 1}
    for clip in sorted(clips, key=lambda c: (order[c.kind], c.part_number or 0, c.rank or 0)):
        if wanted and clip.status != wanted:
            continue
        with st.container(border=True):
            left, right = st.columns([3, 2])
            with left:
                _clip_text(clip, posts.get(clip.id))
            with right:
                _clip_media(clip, renders.get(clip.id))


# ---------------------------------------------------------------- video settings
def _pick_video(videos) -> VideoRow:
    ids = [v.id for v in videos]
    current = st.session_state.get("video_id")
    chosen = st.selectbox(
        "Video",
        ids,
        index=ids.index(current) if current in ids else 0,
        format_func=lambda i: next(
            f"{v.filename}  \u00b7  {fmt_time(v.duration)}  \u00b7  {v.created}"
            for v in videos
            if v.id == i
        ),
    )
    st.session_state["video_id"] = chosen
    video = next(v for v in videos if v.id == chosen)
    cols = st.columns(4)
    cols[0].metric("Length", fmt_time(video.duration))
    cols[1].metric("Size", f"{video.width}x{video.height}")
    cols[2].metric("Step", (video.stage or "added").replace("_", " "))
    cols[3].metric("Status", video.status or "-")
    return video


def _series_box(video: VideoRow) -> None:
    series = get_series(video.id)
    with st.container(border=True):
        c1, c2 = st.columns([3, 1])
        new_name = c1.text_input(
            "Series name",
            series.name if series else "",
            placeholder="e.g. Sand Falling",
            key=f"series-{video.id}",
        )
        c2.write("")
        if c2.button("Save name", key=f"series-save-{video.id}") and new_name.strip():
            info = set_series(video.id, new_name)
            notify(f"Series name saved: {info.name}")
            st.rerun()
        if series:
            st.caption(
                f"Every part: '{series.name} \u2022 Part N' on the cover and caption, "
                f"hashtag #{series.hashtag}, color {series.color}"
            )
        else:
            st.caption("No series name yet: parts are labelled 'Part N' only.")


def _account_box(video: VideoRow) -> None:
    from autoreel.publish.account import account_key_for_video, list_accounts, set_video_account

    accounts = list_accounts()
    if len(accounts) < 2:
        return
    with st.container(border=True):
        keys = [a.key for a in accounts]
        current = account_key_for_video(video.id)
        picked = st.selectbox(
            "Instagram account",
            keys,
            index=keys.index(current) if current in keys else 0,
            format_func=lambda k: account_label(accounts, k),
            key=f"account-{video.id}",
        )
        if picked != current:
            set_video_account(video.id, picked)
            notify("Account saved. Waiting parts: use Rearrange (or /rearrange) for its times.")
            st.rerun()


def _subtitles_box(video: VideoRow) -> None:
    with st.container(border=True):
        choice, detected, confidence = subtitle_status(video.id)
        found = (
            "not checked yet"
            if detected is None
            else (f"found ({confidence:.0%} sure)" if detected else "not found")
        )
        options = {
            "auto": f"Automatic (subtitles in the video: {found})",
            "own": "The video already has subtitles: don't add ours",
            "ours": "Add AutoReel subtitles",
        }
        current = "auto" if choice is None else ("own" if choice else "ours")
        picked = st.radio(
            "Subtitles",
            list(options),
            index=list(options).index(current),
            format_func=options.get,
            key=f"subs-{video.id}",
        )
        if picked != current:
            set_own_subtitles(video.id, None if picked == "auto" else picked == "own")
            notify("Subtitle setting saved. Parts not posted yet will use it.")
            st.rerun()
        if detected is None and st.button(
            "Check the video for subtitles now", key=f"subs-check-{video.id}"
        ):
            with st.spinner("Looking at frames from the video..."):
                try:
                    result = detect_and_save(video.id)
                    notify(
                        "Subtitles found in the video"
                        if result.has_captions
                        else "No subtitles found in the video"
                    )
                except Exception as exc:  # e.g. not transcribed yet
                    st.error(f"Could not check: {exc}")
            st.rerun()


def _delete_box(video: VideoRow) -> None:
    with st.expander("Delete this video"):
        st.caption("Reels already on Instagram are never deleted.")
        c1, c2 = st.columns(2)
        confirm = st.checkbox("Yes, I want to delete it", key=f"del-ok-{video.id}")
        if c1.button(
            "Delete files only (keep stats)", disabled=not confirm, key=f"del-files-{video.id}"
        ):
            try:
                freed = delete_video(video.id).freed_bytes
                notify(f"Deleted files: {freed / 1024**2:.0f} MB freed")
            except DeleteError as exc:
                st.error(str(exc))
            st.rerun()
        if c2.button("Delete everything", disabled=not confirm, key=f"del-all-{video.id}"):
            try:
                delete_video(video.id, everything=True)
                st.session_state.pop("video_id", None)
                notify("Video removed from AutoReel")
            except DeleteError as exc:
                st.error(str(exc))
            st.rerun()


def page_videos() -> None:
    videos = list_videos()
    if not videos:
        st.info("No videos yet. Add one on the **Add video** page.")
        return
    video = _pick_video(videos)
    _series_box(video)
    _account_box(video)
    _subtitles_box(video)
    _delete_box(video)
    busy = task_panel(video)
    st.divider()
    actions(video, busy)
    st.divider()
    clip_cards(video)
