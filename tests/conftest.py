"""Shared test helpers."""

import shutil
import subprocess
from pathlib import Path

import pytest

from autoreel.config import get_settings
from autoreel.database import init_db, reset_engine

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg is not installed")


def make_test_video(
    path: Path, seconds: int = 2, size: str = "320x240", audio: bool = True
) -> Path:
    """Generate a tiny real video with FFmpeg (color bars + a beep)."""
    args = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i"]
    args.append(f"testsrc=duration={seconds}:size={size}:rate=25")
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac", "-shortest"]
    args.append(str(path))
    subprocess.run(args, check=True)
    return path


@pytest.fixture(autouse=True)
def ignore_real_env_file(monkeypatch):
    """Tests never read your real .env (tokens, posting times, ...)."""
    from autoreel.config import Settings

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """Point the app at a temporary data folder and a fresh database."""
    monkeypatch.setenv("AUTOREEL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AUTOREEL_DATABASE_URL", raising=False)
    # Tests must never use your real Instagram settings from .env
    monkeypatch.setenv("AUTOREEL_INSTAGRAM_ACCESS_TOKEN", "")
    monkeypatch.setenv("AUTOREEL_INSTAGRAM_ACCOUNT_ID", "")
    monkeypatch.setenv("AUTOREEL_INSTAGRAM_API_HOST", "graph.facebook.com")
    get_settings.cache_clear()
    reset_engine()
    init_db()
    yield get_settings()
    reset_engine()
    get_settings.cache_clear()
