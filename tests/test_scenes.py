import subprocess

import pytest

from autoreel.media.scenes import detect_scenes
from tests.conftest import needs_ffmpeg


@needs_ffmpeg
def test_detects_hard_cut(tmp_path):
    video = tmp_path / "cut.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:d=2:r=25",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=2:r=25",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        check=True,
    )
    cuts = detect_scenes(video)
    assert any(cut == pytest.approx(2.0, abs=0.1) for cut in cuts)
