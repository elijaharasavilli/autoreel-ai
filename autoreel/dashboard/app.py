"""AutoReel AI dashboard.

Start it from the project folder with:
    python -m streamlit run autoreel/dashboard/app.py

Each page lives in its own file (view_add, view_videos, view_publish, view_overview).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

st.set_page_config(page_title="AutoReel AI", page_icon="\U0001f3ac", layout="wide")

from autoreel.dashboard.common import get_runner  # noqa: E402
from autoreel.dashboard.view_add import page_add_video  # noqa: E402
from autoreel.dashboard.view_overview import (  # noqa: E402
    autopilot_alive,
    page_analytics,
    page_overview,
)
from autoreel.dashboard.view_publish import page_publish  # noqa: E402
from autoreel.dashboard.view_videos import page_videos  # noqa: E402

__all__ = ["autopilot_alive"]  # older scripts and tests import it from here

PAGES = {
    "Videos & clips": page_videos,
    "Add video": page_add_video,
    "Publish": page_publish,
    "Analytics": page_analytics,
    "Overview": page_overview,
}

get_runner()  # start the task runner (and create the database) once

if "notice" in st.session_state:
    st.toast(st.session_state.pop("notice"))

st.sidebar.title("\U0001f3ac AutoReel AI")
page = st.sidebar.radio("Go to", list(PAGES))
st.sidebar.caption("Local, free, and private: everything runs on this computer.")
PAGES[page]()
