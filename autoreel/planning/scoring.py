"""Explainable scoring of a clip made of sentences [first..last].

The score (0-100) is a heuristic estimate of how well a clip stands on its
own and grabs attention. It is NOT a prediction of views.
"""

import re
from dataclasses import dataclass, field

import numpy as np

from autoreel.planning.boundaries import adjacent_similarities, starts_mid_thought
from autoreel.planning.schema import DurationRules
from autoreel.transcription.schema import Sentence
from autoreel.transcription.sentences import SENTENCE_ENDINGS

HOOK_WORDS = {
    "why",
    "how",
    "what",
    "secret",
    "mistake",
    "mistakes",
    "never",
    "always",
    "best",
    "worst",
    "truth",
    "nobody",
    "everyone",
    "stop",
    "imagine",
    "biggest",
    "important",
    "problem",
    "wrong",
    "real",
    "actually",
    "need",
    "must",
    "first",
    "only",
    "hidden",
    "simple",
}
INTENSITY_WORDS = {
    "amazing",
    "incredible",
    "crazy",
    "huge",
    "love",
    "hate",
    "terrible",
    "shocking",
    "unbelievable",
    "insane",
    "powerful",
    "beautiful",
    "scary",
    "dangerous",
    "wow",
}
_WORD = re.compile(r"\w+", re.UNICODE)

START_PADDING = 0.20  # seconds of breathing room before the first word
END_PADDING = 0.35  # and after the last word


@dataclass
class PlanContext:
    sentences: list[Sentence]
    strengths: list[float]
    vectors: np.ndarray
    rules: DurationRules
    duration: float
    adjacent: np.ndarray = field(init=False)
    adjacent_sorted: np.ndarray = field(init=False)
    median_wps: float = field(init=False)

    def __post_init__(self) -> None:
        self.adjacent = adjacent_similarities(self.vectors)
        self.adjacent_sorted = np.sort(self.adjacent)
        rates = [len(_WORD.findall(s.text)) / max(s.end - s.start, 0.1) for s in self.sentences]
        self.median_wps = float(np.median(rates)) if rates else 2.5

    @property
    def count(self) -> int:
        return len(self.sentences)

    def cut_before(self, first: int) -> float:
        return 1.0 if first == 0 else self.strengths[first - 1]

    def cut_after(self, last: int) -> float:
        return 1.0 if last == self.count - 1 else self.strengths[last]

    def span(self, first: int, last: int) -> float:
        return self.sentences[last].end - self.sentences[first].start

    def clip_times(self, first: int, last: int) -> tuple[float, float]:
        """Padded start/end that never reach into the neighbouring sentences."""
        s_first, s_last = self.sentences[first], self.sentences[last]
        start = s_first.start - START_PADDING
        if first > 0:
            previous_end = self.sentences[first - 1].end
            start = max(start, (previous_end + s_first.start) / 2)
        end = s_last.end + END_PADDING
        if last < self.count - 1:
            next_start = self.sentences[last + 1].start
            end = min(end, (s_last.end + next_start) / 2)
        return round(max(start, 0.0), 3), round(min(end, self.duration or end), 3)

    def text(self, first: int, last: int) -> str:
        return " ".join(s.text for s in self.sentences[first : last + 1])


def hook_points(text: str) -> tuple[float, list[str]]:
    words = [w.lower() for w in _WORD.findall(text)]
    points, reasons = 0.0, []
    if "?" in text:
        points += 8
        reasons.append("opens with a question")
    if {"you", "your", "you're", "yourself"} & set(words):
        points += 5
        reasons.append("speaks to the viewer")
    if any(w.isdigit() for w in words):
        points += 4
        reasons.append("uses a number")
    strong = len(HOOK_WORDS & set(words))
    if strong:
        points += min(strong, 2) * 3
        reasons.append("strong opening words")
    if 5 <= len(words) <= 20:
        points += 2
    return min(points, 25.0), reasons


def _coherence(ctx: PlanContext, first: int, last: int) -> float:
    if last > first and len(ctx.adjacent_sorted):
        mean_sim = float(ctx.adjacent[first:last].mean())
        percentile = np.searchsorted(ctx.adjacent_sorted, mean_sim) / len(ctx.adjacent_sorted)
    else:
        percentile = 0.5
    return 20.0 * float(percentile)


def _energy(ctx: PlanContext, first: int, last: int, duration: float) -> tuple[float, float]:
    """(energy points out of 15, speech pace compared with this video's typical pace)."""
    text = ctx.text(first, last)
    words = _WORD.findall(text)
    ratio = (len(words) / max(duration, 0.1)) / max(ctx.median_wps, 0.1)
    energy = 12.0 * min(max((ratio - 0.7) / 0.6, 0.0), 1.0)
    energy += min(text.count("!"), 2) * 1.0
    energy += min(len(INTENSITY_WORDS & {w.lower() for w in words}), 1) * 1.0
    return min(energy, 15.0), ratio


def _flags(ctx, first, last, duration, ends_cleanly, confidence) -> list[str]:
    rules = ctx.rules
    checks = [
        (
            first > 0
            and (starts_mid_thought(ctx.sentences[first].text) or ctx.cut_before(first) < 0.15),
            "starts_mid_thought",
        ),
        (
            last < ctx.count - 1 and (not ends_cleanly or ctx.cut_after(last) < 0.15),
            "ends_mid_thought",
        ),
        (duration < rules.min_seconds, "shorter_than_min"),
        (duration > rules.max_seconds, "longer_than_max"),
        (duration > rules.hard_max_seconds, "over_platform_limit"),
    ]
    flags = [name for bad, name in checks if bad]
    gaps = [ctx.sentences[k + 1].start - ctx.sentences[k].end for k in range(first, last)]
    if gaps and max(gaps) > 3.0:
        flags.append("long_silence_inside")
    if confidence < 0.4:
        flags.append("low_confidence")
    return flags


def score_clip(
    ctx: PlanContext, first: int, last: int
) -> tuple[float, float, list[str], list[str]]:
    """Return (score 0-100, confidence 0-1, explanation lines, quality flags)."""
    rules = ctx.rules
    duration = ctx.span(first, last)
    ends_cleanly = ctx.sentences[last].text.strip().endswith(SENTENCE_ENDINGS)

    hook, hook_reasons = hook_points(ctx.sentences[first].text)
    complete = (
        (8.0 if ends_cleanly else 0.0) + 10.0 * ctx.cut_after(last) + 7.0 * ctx.cut_before(first)
    )
    coherence = _coherence(ctx, first, last)
    energy, ratio = _energy(ctx, first, last, duration)
    fit = 15.0 * (1 - min(abs(duration - rules.preferred_seconds) / rules.preferred_seconds, 1.0))
    explanation = [
        f"Hook {hook:.0f}/25" + (f" ({', '.join(hook_reasons)})" if hook_reasons else ""),
        f"Completeness {complete:.0f}/25 (start cut {ctx.cut_before(first):.2f}, "
        f"end cut {ctx.cut_after(last):.2f})",
        f"Stays on topic {coherence:.0f}/20",
        f"Energy {energy:.0f}/15 (speech pace {ratio:.2f}x typical)",
        f"Length fit {fit:.0f}/15 ({duration:.0f}s vs {rules.preferred_seconds:.0f}s)",
    ]
    score = round(hook + complete + coherence + energy + fit, 1)
    confidence = round(
        0.35 * ctx.cut_before(first) + 0.35 * ctx.cut_after(last) + (0.3 if ends_cleanly else 0.0),
        3,
    )
    return (
        score,
        confidence,
        explanation,
        _flags(ctx, first, last, duration, ends_cleanly, confidence),
    )
