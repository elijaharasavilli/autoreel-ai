"""Autopilot keeps going after a problem, and the dashboard knows when Autopilot runs."""

from datetime import UTC, datetime, timedelta

from autoreel.automation.autopilot import Autopilot
from autoreel.automation.state import update_state


def test_inbox_keeps_running_after_a_problem(app_env, monkeypatch):
    pilot = Autopilot(app_env, printer=lambda m: None)
    rounds = []

    def round_once():
        rounds.append(1)
        if len(rounds) == 1:
            raise OSError("disk full")
        pilot.stop_event.set()

    monkeypatch.setattr(pilot, "inbox_round", round_once)
    monkeypatch.setattr("autoreel.automation.autopilot.INBOX_EVERY", 0)
    pilot.inbox_loop()  # must not raise
    assert len(rounds) == 2


def test_dashboard_sees_a_running_autopilot(app_env):
    from autoreel.dashboard.app import autopilot_alive

    assert not autopilot_alive({})
    assert not autopilot_alive({"heartbeat": "not a date"})
    update_state(app_env, heartbeat=datetime.now(UTC).isoformat())
    assert autopilot_alive({"heartbeat": datetime.now(UTC).isoformat()})
    old = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    assert not autopilot_alive({"heartbeat": old})


def test_env_example_lists_every_setting():
    """Every setting is in .env.example (switched on or as a # comment), and nothing else."""
    import re
    from pathlib import Path

    from autoreel.config import Settings

    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    listed = {k.lower() for k in re.findall(r"^#? ?AUTOREEL_([A-Z0-9_]+)=", text, re.M)}
    assert listed == set(Settings.model_fields)


def test_env_example_loads_and_holds_no_secrets(tmp_path, monkeypatch):
    from pathlib import Path

    from autoreel.config import Settings

    example = Path(__file__).resolve().parents[1] / ".env.example"
    for line in example.read_text(encoding="utf-8").splitlines():
        if any(s in line for s in ("TOKEN=", "SECRET=", "API_HASH=", "API_ID=")):
            assert line.split("=", 1)[1] == "", line
    settings = Settings(_env_file=example)
    assert settings.clip_max_seconds == 180 and settings.publish_also_story is True
