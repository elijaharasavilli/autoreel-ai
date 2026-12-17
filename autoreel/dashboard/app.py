"""AutoReel AI dashboard.

Start it from the project folder with:
    python -m streamlit run autoreel/dashboard/app.py
"""

import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from autoreel.analytics.report import build_report  # noqa: E402
from autoreel.automation.state import load_state, update_state  # noqa: E402
from autoreel.automation.weekly import (  # noqa: E402
    build_weekly_text,
    latest_weekly_report,
    save_weekly_report,
)
from autoreel.captions.service import (  # noqa: E402
    final_caption,
    posts_for_clips,
    save_post_edit,
)
from autoreel.config import get_settings  # noqa: E402
from autoreel.dashboard.data import (  # noqa: E402
    VideoRow,
    latest_renders,
    list_videos,
    set_all_clip_status,
    set_clip_status,
    stats,
    update_clip_text,
)
from autoreel.dashboard.runner import TaskRunner, tail  # noqa: E402
from autoreel.database import init_db  # noqa: E402
from autoreel.ingest import ingest_video  # noqa: E402
from autoreel.media.deletion import DeleteError, delete_video  # noqa: E402
from autoreel.media.tools import MediaError  # noqa: E402
from autoreel.media.video_options import (  # noqa: E402
    detect_and_save,
    set_own_subtitles,
    subtitle_status,
)
from autoreel.models import ClipStatus, ProcessingMode  # noqa: E402
from autoreel.planning.service import latest_plan_clips  # noqa: E402
from autoreel.publish.account import connect, load_account  # noqa: E402
from autoreel.publish.instagram import InstagramError  # noqa: E402
from autoreel.publish.scheduler import (  # noqa: E402
    ScheduleError,
    as_local,
    cancel_post,
    list_queue,
    ready_clips,
    reschedule_post,
    schedule_clips,
)
from autoreel.series.service import get_series, name_from_filename, set_series  # noqa: E402

MODE_HELP = {
    "hybrid": "Hybrid: story parts and best moments",
    "sequential": "Sequential: Part 1, Part 2... in story order",
    "highlights": "Highlights: only the best stand-alone moments",
}
VIDEO_TYPES = ["mp4", "mov", "mkv", "avi", "webm"]

st.set_page_config(page_title="AutoReel AI", page_icon="\U0001f3ac", layout="wide")


@st.cache_resource
def get_runner() -> TaskRunner:
    init_db()
    return TaskRunner()


runner = get_runner()
settings = get_settings()


def fmt_time(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def start_task(video_id: str, name: str, args: list[str]) -> None:
    try:
        runner.start(video_id, name, args)
        st.toast(f"Started: {name}")
    except RuntimeError as exc:
        st.warning(str(exc))


# ---------------------------------------------------------------- Add video
def page_add_video() -> None:
    st.header("Add a video")
    series_name = st.text_input(
        "Series name (shown as 'Sand Falling \u2022 Part 1' on every part)",
        placeholder="e.g. Sand Falling - leave empty to use the file name",
    )
    mode = st.radio(
        "What kind of clips do you want?",
        list(MODE_HELP),
        index=list(MODE_HELP).index("sequential"),
        format_func=MODE_HELP.get,
        horizontal=True,
    )
    from autoreel.publish.account import list_accounts

    accounts = list_accounts()
    account_key = ""
    if len(accounts) > 1:
        account_key = st.selectbox(
            "Instagram account (its language is used for speech and captions)",
            [a.key for a in accounts],
            format_func=lambda k: next(f"{a.name} (@{a.username})" for a in accounts if a.key == k),
        )
    auto_start = st.checkbox("Start transcribing and planning right away", value=True)

    upload_tab, path_tab = st.tabs(["Upload a file", "Add from a file path (big videos)"])
    source: Path | None = None
    copy = True
    with upload_tab:
        uploaded = st.file_uploader("Video file", type=VIDEO_TYPES)
        if uploaded and st.button("Add uploaded video", type="primary"):
            settings.ensure_dirs()
            target = settings.uploads_dir / f"upload_{int(time.time())}_{uploaded.name}"
            with open(target, "wb") as out:
                shutil.copyfileobj(uploaded, out, length=8 * 1024 * 1024)
            source, copy = target, False  # already inside data/uploads
    with path_tab:
        st.caption("Tip: in File Explorer, right-click the video and choose 'Copy as path'.")
        raw_path = st.text_input("Full path to the video")
        keep_copy = st.checkbox(
            "Copy the video into the project (uses more disk space)", value=False
        )
        if raw_path and st.button("Add video from path", type="primary"):
            source, copy = Path(raw_path.strip().strip('"')), keep_copy

    if source is None:
        return
    try:
        with st.spinner("Checking the video..."):
            result = ingest_video(source, mode=ProcessingMode(mode), copy=copy)
    except (MediaError, OSError) as exc:
        st.error(f"Could not add the video: {exc}")
        return

    info = result.info
    st.success(f"Added {source.name}")
    cols = st.columns(4)
    cols[0].metric("Length", fmt_time(info.duration_seconds))
    cols[1].metric("Size", f"{info.width}x{info.height}")
    cols[2].metric("Shape", info.orientation)
    cols[3].metric("Audio", "yes" if info.has_audio else "no")
    for warning in result.warnings:
        st.warning(warning)
    st.session_state["video_id"] = result.video_id
    if account_key:
        from autoreel.publish.account import set_video_account

        set_video_account(result.video_id, account_key)
    chosen_name = series_name.strip() or name_from_filename(source.name.split("_", 2)[-1])
    if chosen_name and mode == "sequential":
        info = set_series(result.video_id, chosen_name)
        st.success(f"Series: {info.name}  (#{info.hashtag})")
    if auto_start and info.has_audio:
        start_task(
            result.video_id, "Transcribe + plan", ["process", result.video_id, "--mode", mode]
        )
    st.info("Open the **Videos & clips** page to follow progress and review clips.")


# ---------------------------------------------------------------- Videos & clips
def task_panel(video: VideoRow) -> bool:
    """Show the background task for this video. Returns True while it runs."""
    task = runner.get(video.id)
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
    task = runner.get(video_id)
    if task is None or not task.running:
        st.rerun(scope="app")  # task finished: refresh the whole page once
        return
    with st.status(f"Running: {task.name}...", expanded=True):
        st.code(tail(task.log_path) or "Starting...", language=None)
        if st.button("Stop", key=f"stop-{video_id}"):
            runner.stop(video_id)
            st.rerun(scope="app")


def notify(message: str) -> None:
    """Show a message after the page reloads."""
    st.session_state["notice"] = message


def actions(video: VideoRow, busy: bool) -> None:
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.subheader("1. Transcribe + plan")
        language = st.selectbox(
            "Language",
            ["auto", "en", "te", "hi"],
            key=f"lang-{video.id}",
            format_func=lambda x: {
                "auto": "Detect",
                "en": "English",
                "te": "Telugu",
                "hi": "Hindi",
            }[x],
        )
        if st.button("Run", key=f"process-{video.id}", disabled=busy, type="primary"):
            start_task(video.id, "Transcribe + plan", ["process", video.id, "--language", language])
            st.rerun()
    with c2:
        st.subheader("2. Re-plan")
        mode = st.selectbox(
            "Mode",
            list(MODE_HELP),
            format_func=MODE_HELP.get,
            key=f"mode-{video.id}",
            index=list(MODE_HELP).index(video.mode) if video.mode in MODE_HELP else 0,
        )
        lo, hi = st.slider(
            "Clip length (seconds)",
            10,
            180,
            (int(settings.clip_min_seconds), int(settings.clip_max_seconds)),
            key=f"len-{video.id}",
        )
        if hi > lo:
            preferred = st.slider(
                "Preferred length",
                lo,
                hi,
                int(min(max(settings.clip_preferred_seconds, lo), hi)),
                key=f"pref-{video.id}",
            )
        else:
            preferred = lo
        split = st.selectbox(
            "How to split story parts",
            ["suspense", "topic"],
            index=0 if settings.split_style == "suspense" else 1,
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
            ]
            if no_llm:
                args.append("--no-llm")
            start_task(video.id, "Plan clips", args)
            st.rerun()
    with c3:
        st.subheader("3. Render")
        layout = st.selectbox("Layout", ["blur", "crop", "fit"], key=f"layout-{video.id}")
        theme = st.selectbox(
            "Subtitles", ["bold", "boxed", "minimal", "none"], key=f"theme-{video.id}"
        )
        render_all = st.checkbox("Render all clips (not only approved)", key=f"all-{video.id}")
        if st.button("Render", key=f"render-{video.id}", disabled=busy):
            args = ["render", video.id, "--layout", layout, "--theme", theme]
            if render_all:
                args.append("--all")
            start_task(video.id, "Render clips", args)
            st.rerun()
    with c4:
        st.subheader("4. Captions")
        st.caption("Instagram caption, hashtags and cover text for each clip.")
        captions_all = st.checkbox("All clips (not only approved)", key=f"capall-{video.id}")
        captions_simple = st.checkbox("Simple captions (no AI)", key=f"capllm-{video.id}")
        redo = st.checkbox("Rewrite existing (keeps your edits)", key=f"capredo-{video.id}")
        if st.button("Write captions", key=f"captions-{video.id}", disabled=busy):
            args = ["captions", video.id]
            if captions_all:
                args.append("--all")
            if captions_simple:
                args.append("--no-llm")
            if redo:
                args.append("--force")
            start_task(video.id, "Write captions", args)
            st.rerun()


def clip_cards(video: VideoRow) -> None:
    plan, clips = latest_plan_clips(video.id)
    if plan is None:
        st.info("No clips yet. Run step 1 above.")
        return
    renders = latest_renders(video.id)
    posts = posts_for_clips([c.id for c in clips])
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
    wanted = {
        "Waiting": ClipStatus.PROPOSED,
        "Approved": ClipStatus.APPROVED,
        "Rejected": ClipStatus.REJECTED,
    }.get(show)
    if st.button("Approve all waiting clips", key=f"approve-all-{video.id}"):
        waiting = [c.id for c in clips if c.status == ClipStatus.PROPOSED]
        set_all_clip_status(waiting, ClipStatus.APPROVED)
        notify(f"\u2705 Approved {len(waiting)} clips")
        st.rerun()

    order = {"sequential": 0, "highlight": 1}
    for clip in sorted(clips, key=lambda c: (order[c.kind], c.part_number or 0, c.rank or 0)):
        if wanted and clip.status != wanted:
            continue
        label = f"Part {clip.part_number}" if clip.kind == "sequential" else f"Top {clip.rank}"
        if clip.kind == "sequential" and (card_series := get_series(clip.video_id)):
            label = f"{card_series.name} \u2022 Part {clip.part_number}"
        icon = {"approved": "\u2705", "rejected": "\u274c"}.get(clip.status.value, "\u23f3")
        with st.container(border=True):
            left, right = st.columns([3, 2])
            with left:
                st.markdown(
                    f"**{icon} {label}** \u00b7 {fmt_time(clip.start)}\u2013{fmt_time(clip.end)} "
                    f"({clip.duration:.0f}s) \u00b7 score **{clip.engagement_score:.0f}** "
                    f"\u00b7 status: **{clip.status.value.upper()}**"
                )
                title = st.text_input("Title", clip.title, key=f"title-{clip.id}")
                hook = st.text_input("Hook (shown at the top)", clip.hook, key=f"hook-{clip.id}")
                st.caption(f"Topic: {clip.topic}  |  {clip.summary}")
                if clip.quality_flags:
                    st.caption("Flags: " + ", ".join(clip.quality_flags))
                b1, b2, b3, b4 = st.columns(4)
                if b1.button("Approve", key=f"ok-{clip.id}", type="primary"):
                    set_clip_status(clip.id, ClipStatus.APPROVED)
                    notify(f"\u2705 Approved: {clip.title}")
                    st.rerun()
                if b2.button("Reject", key=f"no-{clip.id}"):
                    set_clip_status(clip.id, ClipStatus.REJECTED)
                    notify(f"\u274c Rejected: {clip.title}")
                    st.rerun()
                if b3.button("Undo", key=f"undo-{clip.id}"):
                    set_clip_status(clip.id, ClipStatus.PROPOSED)
                    notify(f"\u21a9 Back to waiting: {clip.title}")
                    st.rerun()
                if (title, hook) != (clip.title, clip.hook) and b4.button(
                    "Save text", key=f"save-{clip.id}"
                ):
                    update_clip_text(clip.id, title, hook)
                    notify("\U0001f4be Saved your text")
                    st.rerun()
                with st.expander("Why this clip? / transcript"):
                    for line in clip.explanation:
                        st.write("- " + line)
                    st.write(clip.transcript_text)
                post = posts.get(clip.id)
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
                        post.call_to_action if post else settings.caption_call_to_action,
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
            with right:
                render = renders.get(clip.id)
                if render and Path(render.output_path).exists():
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
                else:
                    st.caption("Not rendered yet.")


def page_videos() -> None:
    videos = list_videos()
    if not videos:
        st.info("No videos yet. Add one on the **Add video** page.")
        return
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

    from autoreel.publish.account import (
        account_key_for_video,
        list_accounts,
        set_video_account,
    )

    accounts = list_accounts()
    if len(accounts) > 1:
        with st.container(border=True):
            keys = [a.key for a in accounts]
            current = account_key_for_video(video.id)
            picked = st.selectbox(
                "Instagram account",
                keys,
                index=keys.index(current) if current in keys else 0,
                format_func=lambda k: next(
                    f"{a.name} (@{a.username})" for a in accounts if a.key == k
                ),
                key=f"account-{video.id}",
            )
            if picked != current:
                set_video_account(video.id, picked)
                notify("Account saved. Waiting parts: use Rearrange (or /rearrange) for its times.")
                st.rerun()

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

    busy = task_panel(video)
    st.divider()
    actions(video, busy)
    st.divider()
    clip_cards(video)


# ---------------------------------------------------------------- Publish
WORKER_KEY = "__publishing_worker__"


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


def page_publish() -> None:
    st.header("Publish to Instagram")

    account = load_account()
    from autoreel.publish.account import LANGUAGES, list_accounts

    with st.container(border=True):
        st.subheader("1. Instagram accounts")
        accounts = list_accounts()
        if accounts:
            for i, acc in enumerate(accounts):
                default = " (default)" if i == 0 else ""
                st.success(
                    f"{acc.name}{default}: @{acc.username} · "
                    f"{LANGUAGES.get(acc.language, acc.language)} videos · "
                    f"posts at {acc.times(settings)} (max {acc.daily_max(settings)}/day)"
                )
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

    with st.container(border=True):
        st.subheader("2. Automatic posting")
        st.caption(
            "Each account posts at its own times (see above). "
            "The worker (or Autopilot) must be running, or the cloud server set up."
        )
        worker = runner.get(WORKER_KEY)
        if worker and worker.running:
            st.success("Worker is running.")
            st.code(tail(worker.log_path, 8) or "Waiting for the next post...", language=None)
            if st.button("Stop worker"):
                runner.stop(WORKER_KEY)
                st.rerun()
        elif autopilot_alive():
            st.info("Autopilot is running and already posts on time, so no worker is needed.")
        else:
            if st.button("Start worker", type="primary", disabled=account is None):
                start_task(WORKER_KEY, "Publishing worker", ["worker"])
                st.rerun()

    with st.container(border=True):
        st.subheader("3. Add clips to the queue")
        videos = list_videos()
        if not videos:
            st.caption("No videos yet.")
        else:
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

    st.subheader("Queue")
    posts = list_queue()
    if not posts:
        st.caption("Nothing scheduled yet.")
    from autoreel.publish.account import list_accounts, post_account_keys

    channels = {a.key: f"{a.name} (@{a.username})" for a in list_accounts()}
    post_keys = post_account_keys() if len(channels) > 1 else {}
    for post in posts:
        when = as_local(post.published_at or post.scheduled_at)
        channel = channels.get(post_keys.get(post.video_id, ""), "")
        icon = {
            "published": "\u2705",
            "failed": "\u26a0\ufe0f",
            "cancelled": "\u274c",
            "publishing": "\u23eb",
        }.get(post.status.value, "\U0001f4c5")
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
            if post.status.value == "scheduled":
                c1, c2 = st.columns(2)
                if c1.button("Cancel", key=f"cancel-{post.id}"):
                    cancel_post(post.id)
                    notify("Cancelled")
                    st.rerun()
                if c2.button("Post at next check (within 1 min)", key=f"now-{post.id}"):
                    from datetime import datetime

                    reschedule_post(post.id, datetime.now().astimezone())
                    notify("Will be posted at the worker's next check")
                    st.rerun()
            elif post.status.value == "published":
                c1, c2 = st.columns(2)
                if c1.button("Post again (I deleted it on Instagram)", key=f"repost-{post.id}"):
                    from autoreel.publish.publisher import repost

                    repost(post.id)
                    notify("Back in the queue: it will be rendered again and posted")
                    st.rerun()
                sure = c2.checkbox("Sure?", key=f"td-ok-{post.id}")
                if c2.button(
                    "Take off Instagram, keep as draft", key=f"td-{post.id}", disabled=not sure
                ):
                    from autoreel.publish.account import account_for_post, get_client
                    from autoreel.publish.drafts import take_down

                    try:
                        client, _ = get_client(account=account_for_post(post.id))
                        take_down(client, post.id)
                        notify("Deleted on Instagram and saved as a draft")
                    except InstagramError as exc:
                        st.error(f"Could not delete: {exc}")
                    st.rerun()
            elif post.status.value == "draft":
                st.caption(
                    "Draft: edit its caption on Videos & clips, then post it again. "
                    "Later parts of the series wait for it."
                )
                c1, c2 = st.columns(2)
                if c1.button("Post again now", key=f"pd-{post.id}"):
                    from autoreel.publish.drafts import post_draft

                    post_draft(post.id)
                    notify("Posting again within a few minutes")
                    st.rerun()
                if c2.button("Remove draft (series goes on)", key=f"dd-{post.id}"):
                    from autoreel.publish.drafts import drop_draft

                    drop_draft(post.id)
                    st.rerun()
            elif post.status.value in ("failed", "cancelled"):
                if st.button("Try again", key=f"retry-{post.id}"):
                    from datetime import datetime

                    reschedule_post(post.id, datetime.now().astimezone())
                    st.rerun()


# ---------------------------------------------------------------- Analytics
def page_analytics() -> None:
    st.header("Analytics")
    st.caption(
        f"Numbers update automatically every {settings.analytics_interval_hours:g} hours "
        "while the worker runs."
    )
    if st.button("Update numbers now"):
        start_task("__analytics__", "Collect analytics", ["analytics-collect", "--force"])
        st.rerun()
    task = runner.get("__analytics__")
    if task and task.running:
        st.info("Collecting numbers from Instagram...")

    report = build_report()
    if report.table.empty:
        st.info("No published Reels yet. Publish your first Reel on the Publish page.")
        return
    t = report.totals
    cols = st.columns(5)
    cols[0].metric("Reels", f"{t['posts']:.0f}")
    cols[1].metric("Views", f"{t['views']:,.0f}")
    cols[2].metric("Likes", f"{t['likes']:,.0f}")
    cols[3].metric("Saves", f"{t['saved']:,.0f}")
    cols[4].metric("Engagement", f"{t['median_engagement_rate']:.1%}")

    st.subheader("Suggestions")
    for advice in report.advice:
        with st.container(border=True):
            st.markdown(f"**{advice.title}**  \n{advice.detail}")
            st.caption(f"{advice.strength} \u00b7 based on {advice.based_on} posts")
    for note in report.notes:
        st.info(note)

    data = report.table[report.table["collected"]]
    if not data.empty:
        st.subheader("Views per Reel")
        chart = data.set_index("title")[["views"]].fillna(0)
        st.bar_chart(chart)
    st.subheader("All Reels")
    show = report.table[
        [
            "posted",
            "title",
            "views",
            "reach",
            "likes",
            "comments",
            "saved",
            "shares",
            "engagement_rate",
            "watch_ratio",
            "duration",
            "kind",
            "permalink",
        ]
    ]
    st.dataframe(
        show,
        hide_index=True,
        use_container_width=True,
        column_config={
            "permalink": st.column_config.LinkColumn("Link", display_text="Open"),
            "engagement_rate": st.column_config.NumberColumn("Engagement", format="percent"),
            "watch_ratio": st.column_config.NumberColumn("Watched", format="percent"),
        },
    )


# ---------------------------------------------------------------- Overview
def autopilot_alive(state: dict | None = None, within_seconds: float = 120) -> bool:
    """Autopilot writes a heartbeat about every 20 seconds while it runs."""
    beat = (state if state is not None else load_state()).get("heartbeat")
    if not beat:
        return False
    from datetime import UTC, datetime

    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(beat)).total_seconds()
    except ValueError:
        return False
    return age < within_seconds


def autopilot_panel() -> None:
    state = load_state()
    with st.container(border=True):
        st.subheader("Autopilot")
        alive = autopilot_alive(state)
        if state.get("paused"):
            st.warning("Paused")
        elif alive:
            st.success("Running in the background")
        else:
            st.error("Not running. Start it with scripts\\install_autostart.ps1")
        st.caption(
            f"Mode: {settings.autopilot_mode} | inbox folder: {settings.inbox_dir} | "
            f"weekly report: {settings.weekly_report_day} {settings.weekly_report_time}"
        )
        c1, c2 = st.columns(2)
        if state.get("paused"):
            if c1.button("Resume", type="primary"):
                update_state(paused=False)
                st.rerun()
        elif c1.button("Pause"):
            update_state(paused=True)
            st.rerun()
        if c2.button("Make weekly report now"):
            save_weekly_report(build_weekly_text())
            notify("\U0001f4dd Weekly report saved")
            st.rerun()
    latest = latest_weekly_report()
    if latest:
        with st.expander(f"Latest weekly report ({latest[0].name})"):
            st.text(latest[1])


def page_overview() -> None:
    st.header("Overview")
    autopilot_panel()
    numbers = stats()
    cols = st.columns(4)
    cols[0].metric("Videos", numbers["videos"])
    cols[1].metric("Clips planned", numbers["clips"])
    cols[2].metric("Approved", numbers["approved"])
    cols[3].metric("Rendered files", numbers["rendered"])
    rows = [
        {
            "Video": v.filename,
            "Length": fmt_time(v.duration),
            "Mode": v.mode,
            "Step": v.stage,
            "Status": v.status,
            "Added": v.created,
        }
        for v in list_videos()
    ]
    if rows:
        st.dataframe(rows, use_container_width=True, hide_index=True)
    st.caption(f"Files are stored in {settings.data_dir}")


# ---------------------------------------------------------------- Layout
if "notice" in st.session_state:
    st.toast(st.session_state.pop("notice"))

st.sidebar.title("\U0001f3ac AutoReel AI")
page = st.sidebar.radio(
    "Go to", ["Videos & clips", "Add video", "Publish", "Analytics", "Overview"]
)
st.sidebar.caption("Local, free, and private: everything runs on this computer.")

if page == "Add video":
    page_add_video()
elif page == "Publish":
    page_publish()
elif page == "Analytics":
    page_analytics()
elif page == "Overview":
    page_overview()
else:
    page_videos()
