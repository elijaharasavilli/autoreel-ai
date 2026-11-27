"""Score every gap between sentences: how good is it as a place to cut?

Signals: topic change (embeddings), pauses, visual scene cuts, and
spoken markers like "Now," or "Next,". Result per gap: 0 (bad) to 1 (great).
"""

import numpy as np

from autoreel.transcription.schema import Sentence

DISCOURSE_MARKERS = (
    "so ",
    "so,",
    "now ",
    "now,",
    "next",
    "okay",
    "ok,",
    "anyway",
    "first",
    "second",
    "third",
    "finally",
    "another",
    "let's",
    "lets ",
    "moving on",
    "in conclusion",
    "to summarize",
    "the next",
    "here's",
    "here is",
)
CONTINUATION_STARTS = (
    "and ",
    "but ",
    "because ",
    "which ",
    "or ",
    "then ",
    "also ",
    "that's why",
    "so that",
)

WEIGHT_SEMANTIC = 0.50
WEIGHT_PAUSE = 0.25
WEIGHT_SCENE = 0.15
WEIGHT_MARKER = 0.10


def starts_with_marker(text: str) -> bool:
    return text.strip().lower().startswith(DISCOURSE_MARKERS)


def starts_with_continuation(text: str) -> bool:
    """Sentences like 'And then...' depend on what came before."""
    return text.strip().lower().startswith(CONTINUATION_STARTS)


def starts_mid_thought(text: str) -> bool:
    """True for 'And then...' or for text that begins with a lowercase letter.

    Lowercase starts usually mean Whisper wrote fast speech without full stops
    and the sentence was split from a longer run.
    """
    if starts_with_continuation(text):
        return True
    first_letter = next((ch for ch in text.strip() if ch.isalpha()), "")
    return first_letter.islower()


def window_similarities(vectors: np.ndarray, window: int = 2) -> np.ndarray:
    """Similarity of the sentences before each gap vs. the sentences after it."""
    n = len(vectors)
    sims = np.zeros(max(n - 1, 0), dtype=np.float32)
    for gap in range(n - 1):
        left = vectors[max(0, gap - window + 1) : gap + 1].mean(axis=0)
        right = vectors[gap + 1 : gap + 1 + window].mean(axis=0)
        denom = float(np.linalg.norm(left) * np.linalg.norm(right)) or 1.0
        sims[gap] = float(left @ right) / denom
    return sims


def depth_scores(sims: np.ndarray) -> np.ndarray:
    """TextTiling depth: how far similarity dips compared to the peaks around it."""
    depths = np.zeros_like(sims)
    for i, value in enumerate(sims):
        left = i
        while left > 0 and sims[left - 1] >= sims[left]:
            left -= 1
        right = i
        while right < len(sims) - 1 and sims[right + 1] >= sims[right]:
            right += 1
        depths[i] = (sims[left] - value) + (sims[right] - value)
    peak = float(depths.max()) if len(depths) else 0.0
    return depths / peak if peak > 0 else depths


def boundary_strengths(
    sentences: list[Sentence], vectors: np.ndarray, scene_times: list[float] | None = None
) -> list[float]:
    """Return one score per gap: strengths[i] is the gap after sentence i."""
    if len(sentences) < 2:
        return []
    scenes = scene_times or []
    # Blend block similarity (smooth) with sentence-to-sentence similarity (sharp),
    # so the cut lands exactly between the last old-topic and first new-topic sentence.
    blended = 0.5 * window_similarities(vectors) + 0.5 * adjacent_similarities(vectors)
    semantic = depth_scores(blended)
    strengths = []
    for i in range(len(sentences) - 1):
        current, following = sentences[i], sentences[i + 1]
        pause = min(max(following.start - current.end, 0.0) / 1.5, 1.0)
        scene = 1.0 if any(current.end - 0.5 <= t <= following.start + 0.5 for t in scenes) else 0.0
        marker = 1.0 if starts_with_marker(following.text) else 0.0
        score = (
            WEIGHT_SEMANTIC * float(semantic[i])
            + WEIGHT_PAUSE * pause
            + WEIGHT_SCENE * scene
            + WEIGHT_MARKER * marker
        )
        strengths.append(round(min(max(score, 0.0), 1.0), 4))
    return strengths


def adjacent_similarities(vectors: np.ndarray) -> np.ndarray:
    """Similarity of each sentence with the next one."""
    if len(vectors) < 2:
        return np.zeros(0, dtype=np.float32)
    return np.einsum("ij,ij->i", vectors[:-1], vectors[1:])
