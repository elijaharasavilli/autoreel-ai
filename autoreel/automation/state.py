"""Small JSON file that remembers Autopilot's state between restarts."""

import json
import threading
from datetime import UTC, datetime
from typing import Any

from autoreel.config import Settings, get_settings

_lock = threading.Lock()


def _path(settings: Settings):
    settings.ensure_dirs()
    return settings.data_dir / "autopilot_state.json"


def load_state(settings: Settings | None = None) -> dict[str, Any]:
    path = _path(settings or get_settings())
    with _lock:
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}


def update_state(settings: Settings | None = None, **changes) -> dict[str, Any]:
    path = _path(settings or get_settings())
    with _lock:
        state = {}
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                state = {}
        state.update(changes)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
        tmp.replace(path)
        return state


def is_paused(settings: Settings | None = None) -> bool:
    return bool(load_state(settings).get("paused", False))


def heartbeat(settings: Settings | None = None) -> None:
    update_state(settings, heartbeat=datetime.now(UTC).isoformat())
