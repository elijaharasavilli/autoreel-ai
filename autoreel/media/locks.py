"""One job per video: two programs must never transcribe the same video at once.

A small '.busy' file in the video's work folder holds the program's process ID.
If that program is gone (laptop restarted, task stopped), the lock is taken over.
"""

import ctypes
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from autoreel.config import Settings, get_settings


class VideoBusyError(Exception):
    pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_path(video_id: str, settings: Settings) -> Path:
    return settings.work_dir / video_id / ".busy"


def lock_owner(video_id: str, settings: Settings | None = None) -> int | None:
    """Process ID working on this video right now, or None."""
    path = _lock_path(video_id, settings or get_settings())
    try:
        pid = int(path.read_text().strip() or 0)
    except (OSError, ValueError):
        return None
    return pid if pid != os.getpid() and pid_alive(pid) else None


@contextmanager
def video_lock(video_id: str, settings: Settings | None = None):
    settings = settings or get_settings()
    path = _lock_path(video_id, settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = lock_owner(video_id, settings)
    if owner:
        raise VideoBusyError(
            f"This video is already being processed by another AutoReel program "
            f"(process {owner}). Wait for it to finish."
        )
    path.write_text(str(os.getpid()))
    try:
        yield
    finally:
        try:
            if path.read_text().strip() == str(os.getpid()):
                path.unlink()
        except OSError:
            pass
