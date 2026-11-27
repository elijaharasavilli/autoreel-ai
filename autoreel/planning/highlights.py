"""Mode B: find the best stand-alone moments anywhere in the video."""

from dataclasses import dataclass

import numpy as np

from autoreel.planning.boundaries import starts_mid_thought
from autoreel.planning.scoring import PlanContext, score_clip

MIN_START_STRENGTH = 0.2  # a highlight should begin at a reasonable cut point
DUPLICATE_SIMILARITY = 0.9  # skip clips that say almost the same thing


@dataclass
class Candidate:
    first: int
    last: int
    score: float
    confidence: float
    explanation: list[str]
    flags: list[str]


def generate_candidates(ctx: PlanContext) -> list[Candidate]:
    rules = ctx.rules
    candidates: list[Candidate] = []
    for first in range(ctx.count):
        if first > 0 and (
            ctx.cut_before(first) < MIN_START_STRENGTH
            or (starts_mid_thought(ctx.sentences[first].text) and ctx.cut_before(first) < 0.5)
        ):
            continue
        for last in range(first, ctx.count):
            duration = ctx.span(first, last)
            if duration > rules.max_seconds:
                break
            if duration < rules.min_seconds:
                continue
            score, confidence, explanation, flags = score_clip(ctx, first, last)
            candidates.append(Candidate(first, last, score, confidence, explanation, flags))
    return candidates


def _overlaps(a: Candidate, b: Candidate) -> bool:
    return a.first <= b.last and b.first <= a.last


def select_highlights(ctx: PlanContext, max_clips: int) -> list[Candidate]:
    """Best-first selection without overlaps or near-duplicate content."""
    chosen: list[Candidate] = []
    centroids: list[np.ndarray] = []
    for candidate in sorted(generate_candidates(ctx), key=lambda c: c.score, reverse=True):
        if len(chosen) >= max_clips:
            break
        if any(_overlaps(candidate, other) for other in chosen):
            continue
        centroid = ctx.vectors[candidate.first : candidate.last + 1].mean(axis=0)
        norm = float(np.linalg.norm(centroid)) or 1.0
        centroid = centroid / norm
        if any(float(centroid @ c) > DUPLICATE_SIMILARITY for c in centroids):
            continue
        chosen.append(candidate)
        centroids.append(centroid)
    return chosen


def default_max_clips(video_seconds: float) -> int:
    """About one highlight per two minutes of video, between 3 and 12."""
    return int(min(max(round(video_seconds / 120), 3), 12))
