from pathlib import Path

import pytest

from autoreel.media.probe import check_video, parse_fraction, parse_probe, probe_video
from autoreel.media.tools import InvalidVideoError
from tests.conftest import make_test_video, needs_ffmpeg


def fake_probe(**video_overrides):
    video = {
        "codec_type": "video",
        "codec_name": "h264",
        "width": 1920,
        "height": 1080,
        "r_frame_rate": "30/1",
        "avg_frame_rate": "30/1",
    }
    video.update(video_overrides)
    return {
        "format": {"format_name": "mov,mp4", "duration": "120.5", "size": "1000"},
        "streams": [video, {"codec_type": "audio", "codec_name": "aac", "channels": 2}],
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [("30/1", 30.0), ("30000/1001", 29.97), ("0/0", 0.0), ("25", 25.0), (None, 0.0), ("x", 0.0)],
)
def test_parse_fraction(text, expected):
    assert parse_fraction(text) == pytest.approx(expected, abs=0.01)


def test_phone_rotation_swaps_width_and_height():
    data = fake_probe(side_data_list=[{"rotation": -90}])
    info = parse_probe(data, Path("phone.mp4"))
    assert info.rotation == 270
    assert (info.width, info.height) == (1080, 1920)
    assert info.orientation == "portrait"


def test_variable_frame_rate_is_detected():
    info = parse_probe(fake_probe(avg_frame_rate="2400/100"), Path("vfr.mp4"))
    assert info.is_variable_frame_rate


def test_cover_art_is_not_treated_as_video():
    data = fake_probe(disposition={"attached_pic": 1})
    with pytest.raises(InvalidVideoError, match="no video stream"):
        parse_probe(data, Path("song.mp4"))


def test_unsupported_extension(tmp_path):
    bad = tmp_path / "notes.txt"
    bad.write_text("hello")
    with pytest.raises(InvalidVideoError, match="Unsupported"):
        probe_video(bad)


def test_missing_file(tmp_path):
    with pytest.raises(InvalidVideoError, match="not found"):
        probe_video(tmp_path / "nothing.mp4")


@needs_ffmpeg
def test_corrupted_file(tmp_path):
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"this is not a real video" * 100)
    with pytest.raises(InvalidVideoError):
        probe_video(broken)


@needs_ffmpeg
def test_real_video(tmp_path):
    info = probe_video(make_test_video(tmp_path / "clip.mp4", seconds=2))
    assert info.duration_seconds == pytest.approx(2.0, abs=0.2)
    assert (info.width, info.height) == (320, 240)
    assert info.video_codec == "h264"
    assert info.has_audio
    assert info.orientation == "landscape"


@needs_ffmpeg
def test_video_without_audio_gets_warning(tmp_path):
    info = probe_video(make_test_video(tmp_path / "silent.mp4", audio=False))
    assert not info.has_audio
    assert any("No audio" in w for w in check_video(info))
