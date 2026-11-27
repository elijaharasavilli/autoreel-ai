"""Run long tasks (transcribe, plan, render) in the background.

The dashboard starts the normal command line tool as a separate process,
so the page stays responsive and the work continues even if you refresh.
"""

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from autoreel.config import PROJECT_ROOT, get_settings


@dataclass
class Task:
    name: str
    process: subprocess.Popen
    log_path: Path

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    @property
    def exit_code(self) -> int | None:
        return self.process.poll()


class TaskRunner:
    """At most one task per video at a time."""

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}

    def log_path(self, video_id: str) -> Path:
        folder = get_settings().logs_dir / "tasks"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{video_id}.log"

    def get(self, video_id: str) -> Task | None:
        return self.tasks.get(video_id)

    def is_running(self, video_id: str) -> bool:
        task = self.tasks.get(video_id)
        return bool(task and task.running)

    def start(self, video_id: str, name: str, cli_args: list[str]) -> Task:
        if self.is_running(video_id):
            raise RuntimeError("A task is already running for this video.")
        log_path = self.log_path(video_id)
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no black console window on Windows
        log_file = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 (kept open by the child)
        process = subprocess.Popen(
            [sys.executable, "-m", "autoreel.cli", *cli_args],
            cwd=PROJECT_ROOT,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=flags,
        )
        log_file.close()  # the child process has its own handle
        task = Task(name, process, log_path)
        self.tasks[video_id] = task
        return task

    def stop(self, video_id: str) -> None:
        task = self.tasks.get(video_id)
        if task and task.running:
            task.process.terminate()
            task.process.wait(timeout=10)


def tail(path: Path, lines: int = 15) -> str:
    """Last lines of a log, treating progress updates (\\r) as new lines."""
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r", "\n")
    kept = [line for line in text.split("\n") if line.strip()]
    return "\n".join(kept[-lines:])
