"""Build the data of the web page (docs/index.html) with the real planner.

    python -m scripts.build_page

It reads docs/page/story.txt, gives every word a time at normal reading speed (a real video gets
these times from faster-whisper), runs AutoReel's own suspense scoring and cut planning, and
writes docs/page/data.js together with the planner's word lists. docs/page/planner.js is the same
planner in JavaScript, for a visitor's own text. tests/test_page.py checks that both agree.
"""

import json
import re
from pathlib import Path

from autoreel.planning import boundaries, embeddings, suspense
from autoreel.planning.boundaries import boundary_strengths
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.scoring import PlanContext
from autoreel.planning.sequential import plan_sequential
from autoreel.planning.suspense import suspense_scores
from autoreel.transcription import sentences as sentence_rules
from autoreel.transcription.schema import Segment, Sentence, Word
from autoreel.transcription.sentences import build_sentences

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "page"
SECONDS_PER_WORD = 0.40  # 150 words a minute
PAUSE = {",": 0.25, ".": 0.55, "?": 0.75, "!": 0.65}
PARAGRAPH_PAUSE = 1.1
DEFAULT = DurationRules()


def timed_segments(text: str) -> list[Segment]:
    """One segment per paragraph. Longer words take longer, and full stops get a pause."""
    segments, t = [], 0.0
    for n, paragraph in enumerate(p for p in re.split(r"\n\s*\n", text) if p.strip()):
        words = []
        for token in paragraph.split():
            length = SECONDS_PER_WORD * (0.55 + 0.09 * min(len(token), 12))
            words.append(Word(start=round(t, 2), end=round(t + length, 2), text=" " + token))
            t += length + PAUSE.get(token[-1], 0.0)
        segments.append(
            Segment(id=n, start=words[0].start, end=words[-1].end, text=paragraph, words=words)
        )
        t += PARAGRAPH_PAUSE
    return segments


def context(sentences: list[Sentence]) -> PlanContext:
    vectors = TfidfEmbedder().embed([s.text for s in sentences])
    return PlanContext(
        sentences=sentences,
        strengths=boundary_strengths(sentences, vectors),
        vectors=vectors,
        rules=DEFAULT,
        duration=sentences[-1].end + 1.0,
    )


def by_the_clock(sentences: list[Sentence], seconds: float = 120.0) -> list[tuple[int, int]]:
    """What a simple tool does: a new part every two minutes, at the next full stop."""
    parts, first = [], 0
    for i, s in enumerate(sentences):
        if s.end - sentences[first].start >= seconds and i < len(sentences) - 1:
            parts.append((first, i))
            first = i + 1
    return [*parts, (first, len(sentences) - 1)]


def plan(text: str) -> dict:
    sentences = build_sentences(timed_segments(text))
    ctx = context(sentences)
    scores = suspense_scores(sentences, ctx.median_wps)
    return {
        "sentences": [
            {
                "start": s.start,
                "end": s.end,
                "text": s.text,
                "score": x.score,
                "why": x.reasons,
                "words": [[w.text.strip(), w.start, w.end] for w in s.words],
            }
            for s, x in zip(sentences, scores, strict=True)
        ],
        "autoreel": plan_sequential(ctx, style="suspense"),
        "clock": by_the_clock(sentences),
    }


def lists() -> dict:
    """The word lists and limits, read from the planner, so the page can never use older ones."""
    return {
        "stopwords": sorted(embeddings.STOPWORDS),
        "tension": sorted(suspense.TENSION_WORDS),
        "phrases": list(suspense.CLIFFHANGER_PHRASES),
        "markers": list(boundaries.DISCOURSE_MARKERS),
        "continuations": list(boundaries.CONTINUATION_STARTS),
        "endings": list(sentence_rules.SENTENCE_ENDINGS),
        "abbreviations": sorted(sentence_rules.ABBREVIATIONS),
        "clause": list(sentence_rules.CLAUSE_ENDINGS),
        "min": DEFAULT.min_seconds,
        "preferred": DEFAULT.preferred_seconds,
        "max": DEFAULT.max_seconds,
    }


def data_js() -> str:
    story = (PAGE / "story.txt").read_text(encoding="utf-8")

    def dump(value) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    return f"globalThis.STORY={dump(plan(story))};\nglobalThis.LISTS={dump(lists())};\n"


if __name__ == "__main__":
    (PAGE / "data.js").write_text(data_js(), encoding="utf-8", newline="\n")
    print("docs/page/data.js is ready")
