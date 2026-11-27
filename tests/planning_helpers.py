"""Build fake transcripts for planner tests."""

from datetime import UTC, datetime

from autoreel.planning.boundaries import boundary_strengths
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.scoring import PlanContext
from autoreel.transcription.schema import Segment, Sentence, Transcript, Word

COOKING = [
    "Today I will show you how to cook perfect rice.",
    "Wash the rice in cold water three times.",
    "Soak the rice for twenty minutes before cooking.",
    "Use two cups of water for every cup of rice.",
    "Cook the rice on low heat with the lid closed.",
    "Let the cooked rice rest for five minutes.",
]
CRICKET = [
    "Now let's talk about cricket batting technique.",
    "A good cricket batsman watches the ball closely.",
    "Keep the cricket bat straight when you defend.",
    "Move your feet towards the ball before the shot.",
    "Practice batting drills in the cricket nets daily.",
    "Batting gets easier with steady cricket practice.",
]


def make_sentences(texts, seconds=5.0, gap=0.3, extra_gaps=None):
    extra_gaps = extra_gaps or {}
    sentences, t = [], 0.0
    for i, text in enumerate(texts):
        t += extra_gaps.get(i, 0.0)
        tokens = text.split()
        step = seconds / len(tokens)
        words = [
            Word(start=t + k * step, end=t + (k + 1) * step, text=" " + tok)
            for k, tok in enumerate(tokens)
        ]
        sentences.append(Sentence(id=i, start=t, end=t + seconds, text=text, words=words))
        t += seconds + gap
    return sentences


def make_context(sentences, rules=None, scenes=None):
    vectors = TfidfEmbedder().embed([s.text for s in sentences])
    return PlanContext(
        sentences=sentences,
        strengths=boundary_strengths(sentences, vectors, scenes),
        vectors=vectors,
        rules=rules or DurationRules(min_seconds=10, preferred_seconds=25, max_seconds=40),
        duration=sentences[-1].end + 1.0,
    )


def make_transcript(video_id, sentences):
    segments = [
        Segment(id=s.id, start=s.start, end=s.end, text=s.text, words=s.words) for s in sentences
    ]
    return Transcript(
        video_id=video_id,
        language="en",
        language_probability=0.99,
        model="fake",
        duration=sentences[-1].end + 1.0,
        created_at=datetime.now(UTC),
        segments=segments,
        sentences=sentences,
    )
