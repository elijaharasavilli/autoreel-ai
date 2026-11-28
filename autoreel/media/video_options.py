"""Per-video options: own subtitles in the source video (detected or chosen by you)."""

import logging
from pathlib import Path

from autoreel.database import session_scope
from autoreel.media.burned_captions import CaptionDetection, detect_burned_captions
from autoreel.models import Video, VideoOptions

log = logging.getLogger(__name__)


def _options(session, video_id: str) -> VideoOptions:
    options = session.get(VideoOptions, video_id)
    if options is None:
        options = VideoOptions(video_id=video_id)
        session.add(options)
    return options


def detect_and_save(video_id: str, sentences=None) -> CaptionDetection:
    """Look for subtitles already in the picture and remember the answer."""
    if sentences is None:
        from autoreel.transcription.service import load_transcript

        sentences = load_transcript(video_id).sentences
    with session_scope() as session:
        path = Path(session.get(Video, video_id).stored_path)
    detection = detect_burned_captions(path, sentences)
    with session_scope() as session:
        options = _options(session, video_id)
        options.detected_subtitles = detection.has_captions
        options.detection_confidence = detection.confidence
    log.info(
        "Own subtitles in %s: %s (%.2f)", video_id, detection.has_captions, detection.confidence
    )
    return detection


def set_own_subtitles(video_id: str, choice: bool | None) -> None:
    """True = the video has subtitles (don't add ours), False = add ours, None = automatic."""
    with session_scope() as session:
        _options(session, video_id).has_own_subtitles = choice


def subtitle_status(video_id: str) -> tuple[bool | None, bool | None, float]:
    """(your choice, detected, confidence)."""
    with session_scope() as session:
        options = session.get(VideoOptions, video_id)
        if options is None:
            return None, None, 0.0
        return options.has_own_subtitles, options.detected_subtitles, options.detection_confidence


def video_has_own_subtitles(video_id: str, detect_if_unknown: bool = True) -> bool:
    choice, detected, _ = subtitle_status(video_id)
    if choice is not None:
        return choice
    if detected is None and detect_if_unknown:
        try:
            detected = detect_and_save(video_id).has_captions
        except Exception as exc:  # detection must never block rendering
            log.warning("Subtitle detection failed for %s: %s", video_id, exc)
            return False
    return bool(detected)
