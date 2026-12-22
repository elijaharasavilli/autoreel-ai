"""Add video page."""

import shutil
import time
from pathlib import Path

import streamlit as st

from autoreel.dashboard.common import (
    MODE_HELP,
    VIDEO_TYPES,
    account_label,
    fmt_time,
    settings,
    start_task,
)
from autoreel.ingest import ingest_video
from autoreel.media.tools import MediaError
from autoreel.models import ProcessingMode
from autoreel.series.service import name_from_filename, set_series


def _choose_account() -> str:
    from autoreel.publish.account import list_accounts

    accounts = list_accounts()
    if len(accounts) < 2:
        return ""
    return st.selectbox(
        "Instagram account (its language is used for speech and captions)",
        [a.key for a in accounts],
        format_func=lambda k: account_label(accounts, k),
    )


def _pick_source() -> tuple[Path | None, bool]:
    """The video to add, from an upload or a path. Returns (file, copy it into the project?)."""
    upload_tab, path_tab = st.tabs(["Upload a file", "Add from a file path (big videos)"])
    source: Path | None = None
    copy = True
    with upload_tab:
        uploaded = st.file_uploader("Video file", type=VIDEO_TYPES)
        if uploaded and st.button("Add uploaded video", type="primary"):
            cfg = settings()
            cfg.ensure_dirs()
            target = cfg.uploads_dir / f"upload_{int(time.time())}_{uploaded.name}"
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
    return source, copy


def _show_added(source: Path, result) -> None:
    info = result.info
    st.success(f"Added {source.name}")
    cols = st.columns(4)
    cols[0].metric("Length", fmt_time(info.duration_seconds))
    cols[1].metric("Size", f"{info.width}x{info.height}")
    cols[2].metric("Shape", info.orientation)
    cols[3].metric("Audio", "yes" if info.has_audio else "no")
    for warning in result.warnings:
        st.warning(warning)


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
    account_key = _choose_account()
    auto_start = st.checkbox("Start transcribing and planning right away", value=True)
    source, copy = _pick_source()
    if source is None:
        return
    try:
        with st.spinner("Checking the video..."):
            result = ingest_video(source, mode=ProcessingMode(mode), copy=copy)
    except (MediaError, OSError) as exc:
        st.error(f"Could not add the video: {exc}")
        return
    _show_added(source, result)
    info = result.info
    st.session_state["video_id"] = result.video_id
    if account_key:
        from autoreel.publish.account import set_video_account

        set_video_account(result.video_id, account_key)
    chosen_name = series_name.strip() or name_from_filename(source.name.split("_", 2)[-1])
    if chosen_name and mode == "sequential":
        series = set_series(result.video_id, chosen_name)  # its own name: `info` is still the video
        st.success(f"Series: {series.name}  (#{series.hashtag})")
    if auto_start and info.has_audio:
        start_task(
            result.video_id, "Transcribe + plan", ["process", result.video_id, "--mode", mode]
        )
    st.info("Open the **Videos & clips** page to follow progress and review clips.")
