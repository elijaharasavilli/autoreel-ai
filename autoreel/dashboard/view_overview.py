"""Overview and Analytics pages, and the Autopilot panel."""

import streamlit as st

from autoreel.analytics.report import build_report
from autoreel.automation.state import load_state, update_state
from autoreel.automation.weekly import build_weekly_text, latest_weekly_report, save_weekly_report
from autoreel.dashboard.common import fmt_time, notify, runner, settings, start_task
from autoreel.dashboard.data import list_videos, stats

TABLE_COLUMNS = [
    "posted", "title", "views", "reach", "likes", "comments", "saved", "shares",
    "engagement_rate", "watch_ratio", "duration", "kind", "permalink",
]  # fmt: skip


# ---------------------------------------------------------------- Analytics
def _totals(t: dict) -> None:
    cols = st.columns(5)
    cols[0].metric("Reels", f"{t['posts']:.0f}")
    cols[1].metric("Views", f"{t['views']:,.0f}")
    cols[2].metric("Likes", f"{t['likes']:,.0f}")
    cols[3].metric("Saves", f"{t['saved']:,.0f}")
    cols[4].metric("Engagement", f"{t['median_engagement_rate']:.1%}")


def _advice(report) -> None:
    st.subheader("Suggestions")
    for advice in report.advice:
        with st.container(border=True):
            st.markdown(f"**{advice.title}**  \n{advice.detail}")
            st.caption(f"{advice.strength} \u00b7 based on {advice.based_on} posts")
    for note in report.notes:
        st.info(note)


def _reels_table(table) -> None:
    data = table[table["collected"]]
    if not data.empty:
        st.subheader("Views per Reel")
        st.bar_chart(data.set_index("title")[["views"]].fillna(0))
    st.subheader("All Reels")
    st.dataframe(
        table[TABLE_COLUMNS],
        hide_index=True,
        use_container_width=True,
        column_config={
            "permalink": st.column_config.LinkColumn("Link", display_text="Open"),
            "engagement_rate": st.column_config.NumberColumn("Engagement", format="percent"),
            "watch_ratio": st.column_config.NumberColumn("Watched", format="percent"),
        },
    )


def page_analytics() -> None:
    st.header("Analytics")
    st.caption(
        f"Numbers update automatically every {settings().analytics_interval_hours:g} hours "
        "while the worker runs."
    )
    if st.button("Update numbers now"):
        start_task("__analytics__", "Collect analytics", ["analytics-collect", "--force"])
        st.rerun()
    task = runner().get("__analytics__")
    if task and task.running:
        st.info("Collecting numbers from Instagram...")
    report = build_report()
    if report.table.empty:
        st.info("No published Reels yet. Publish your first Reel on the Publish page.")
        return
    _totals(report.totals)
    _advice(report)
    _reels_table(report.table)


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


def _autopilot_status(state: dict) -> None:
    if state.get("paused"):
        st.warning("Paused")
    elif autopilot_alive(state):
        st.success("Running in the background")
    else:
        st.error("Not running. Start it with scripts\\install_autostart.ps1")
    cfg = settings()
    st.caption(
        f"Mode: {cfg.autopilot_mode} | inbox folder: {cfg.inbox_dir} | "
        f"weekly report: {cfg.weekly_report_day} {cfg.weekly_report_time}"
    )


def autopilot_panel() -> None:
    state = load_state()
    with st.container(border=True):
        st.subheader("Autopilot")
        _autopilot_status(state)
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
    st.caption(f"Files are stored in {settings().data_dir}")
