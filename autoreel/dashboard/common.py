"""Shared by every dashboard page: the background task runner, small formatters and messages."""

import streamlit as st

from autoreel.config import get_settings
from autoreel.dashboard.runner import TaskRunner
from autoreel.database import init_db

MODE_HELP = {
    "hybrid": "Hybrid: story parts and best moments",
    "sequential": "Sequential: Part 1, Part 2... in story order",
    "highlights": "Highlights: only the best stand-alone moments",
}
VIDEO_TYPES = ["mp4", "mov", "mkv", "avi", "webm"]
WORKER_KEY = "__publishing_worker__"


@st.cache_resource
def get_runner() -> TaskRunner:
    init_db()
    return TaskRunner()


def runner() -> TaskRunner:
    return get_runner()


def settings():
    """Read every time (not once at import), so the pages always use the current settings."""
    return get_settings()


def fmt_time(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def start_task(video_id: str, name: str, args: list[str]) -> None:
    try:
        runner().start(video_id, name, args)
        st.toast(f"Started: {name}")
    except RuntimeError as exc:
        st.warning(str(exc))


def notify(message: str) -> None:
    """Show a message after the page reloads."""
    st.session_state["notice"] = message


def account_label(accounts, key: str) -> str:
    return next(f"{a.name} (@{a.username})" for a in accounts if a.key == key)
