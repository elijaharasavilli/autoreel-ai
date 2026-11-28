"""Does the source video already have subtitles burned into the picture?

No OCR needed: burned-in subtitles are rows of bright text that
1. appear while someone is speaking,
2. change from sentence to sentence, and
3. are mostly gone during pauses.
Logos and watermarks are bright too, but they never change, so they are ignored.
"""

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from autoreel.media.tools import NO_WINDOW, find_tool, run_tool
from autoreel.transcription.schema import Sentence

FRAME_WIDTH = 640
BANDS = 16  # the frame is split into horizontal stripes
MAX_SPEECH_SAMPLES = 24
MAX_PAUSE_SAMPLES = 10


@dataclass
class CaptionDetection:
    has_captions: bool
    confidence: float  # 0..1
    band: tuple[float, float] | None = None  # vertical position (0 = top, 1 = bottom)
    details: dict = field(default_factory=dict)


def grab_gray_frame(video: Path, at_seconds: float) -> np.ndarray | None:
    """One small grayscale frame as a 2-D array (rows x columns)."""
    try:
        result = subprocess.run(
            [
                find_tool("ffmpeg"),
                "-v",
                "error",
                "-ss",
                f"{max(at_seconds, 0):.2f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-vf",
                f"scale={FRAME_WIDTH}:-2,format=gray",
                "-f",
                "rawvideo",
                "-",
            ],
            capture_output=True,
            timeout=60,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    data = result.stdout
    if result.returncode != 0 or not data or len(data) % FRAME_WIDTH:
        return None
    return np.frombuffer(data, dtype=np.uint8).reshape(-1, FRAME_WIDTH)


def frame_height(video: Path) -> int:
    probe = run_tool(
        [
            find_tool("ffprobe"),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(video),
        ],
        timeout=30,
    )
    try:
        width, height = (int(x) for x in probe.stdout.strip().split(",")[:2])
        return int(round(height * FRAME_WIDTH / width / 2) * 2)
    except ValueError:
        return 0


def text_rows(frame: np.ndarray) -> np.ndarray:
    """1 for rows that look like subtitle text, else 0.

    Subtitles are bright letters with a dark outline or shadow, so a text row has
    many sharp light/dark edges, clearly more than the rest of the picture.
    The threshold adapts to each frame, so busy or noisy pictures are not mistaken for text.
    """
    values = frame.astype(np.int16)
    sharp = (np.abs(values[:, 2:] - values[:, :-2]) > 110) & (
        np.maximum(values[:, 2:], values[:, :-2]) > 170
    )
    edges = sharp.sum(axis=1)
    baseline = float(np.median(edges))
    return (edges >= max(8.0, baseline * 2.5 + 6)).astype(np.float32)


def band_scores(frame: np.ndarray) -> tuple[np.ndarray, list[np.ndarray]]:
    """Per band: share of text-like rows, and the bright pixels of those text rows."""
    rows = text_rows(frame)
    bands = np.array_split(np.arange(frame.shape[0]), BANDS)
    scores = np.array([rows[idx].mean() if len(idx) else 0.0 for idx in bands])
    bright = frame > 200
    masks = [bright[idx] * rows[idx][:, None].astype(bool) for idx in bands]
    return scores, masks


def _text_change(a: np.ndarray, b: np.ndarray) -> float:
    """How different the text pixels of two frames are (0 = identical)."""
    union = a | b
    if not union.any():
        return 0.0
    return float((a ^ b).sum() / union.sum())


def _sample_times(sentences: list[Sentence]) -> tuple[list[float], list[float]]:
    speech = [(s.start + s.end) / 2 for s in sentences if s.end - s.start >= 1.0]
    if len(speech) > MAX_SPEECH_SAMPLES:
        step = len(speech) / MAX_SPEECH_SAMPLES
        speech = [speech[int(i * step)] for i in range(MAX_SPEECH_SAMPLES)]
    pauses = [
        (a.end + b.start) / 2
        for a, b in zip(sentences, sentences[1:], strict=False)
        if b.start - a.end >= 1.2
    ]
    if len(pauses) > MAX_PAUSE_SAMPLES:
        step = len(pauses) / MAX_PAUSE_SAMPLES
        pauses = [pauses[int(i * step)] for i in range(MAX_PAUSE_SAMPLES)]
    return speech, pauses


def detect_burned_captions(video: Path, sentences: list[Sentence]) -> CaptionDetection:
    speech_times, pause_times = _sample_times(sentences)
    speech = [f for f in (grab_gray_frame(video, t) for t in speech_times) if f is not None]
    if len(speech) < 4:
        return CaptionDetection(False, 0.0, details={"reason": "not enough speech to check"})
    pauses = [f for f in (grab_gray_frame(video, t) for t in pause_times) if f is not None]

    speech_scores, speech_masks = zip(*(band_scores(f) for f in speech), strict=True)
    speech_scores = np.array(speech_scores)  # frames x bands
    present = (speech_scores >= 0.25).mean(axis=0)  # how often each band has text

    changing = np.zeros(BANDS)
    for b in range(BANDS):
        diffs = [
            _text_change(a[b], c[b])
            for a, c in zip(speech_masks, speech_masks[1:], strict=False)
            if a[b].size and a[b].shape == c[b].shape and (a[b].any() or c[b].any())
        ]
        changing[b] = float(np.mean(diffs)) if diffs else 0.0

    in_pauses = np.zeros(BANDS)
    if pauses:
        pause_scores = np.array([band_scores(f)[0] for f in pauses])
        in_pauses = (pause_scores >= 0.25).mean(axis=0)

    best, best_conf = None, 0.0
    for b in range(BANDS):
        if present[b] < 0.5 or changing[b] < 0.25:
            continue  # rarely text, or never changes (logo / static title)
        if pauses and present[b] - in_pauses[b] < 0.25:
            continue  # text is there just as much without speech: not subtitles
        confidence = min(1.0, present[b] * (0.5 + min(changing[b], 0.5)))
        if confidence > best_conf:
            best, best_conf = b, confidence

    details = {
        "speech_frames": len(speech),
        "pause_frames": len(pauses),
        "text_presence": [round(float(x), 2) for x in present],
        "text_change": [round(float(x), 2) for x in changing],
    }
    if best is None:
        return CaptionDetection(False, 0.0, details=details)
    band = (best / BANDS, (best + 1) / BANDS)
    return CaptionDetection(True, round(best_conf, 2), band, details)
