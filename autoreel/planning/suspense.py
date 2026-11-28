"""Suspense: how strongly does a moment make people want the next part?

Used to end story parts on cliffhangers. Each sentence gets a score from 0 to 1
as a possible LAST sentence of a part, with reasons you can read.
Signals: an open question, tension words, a dramatic pause right after,
rising energy, and sentences that hint something is about to happen.
"""

import re
from dataclasses import dataclass, field

from autoreel.transcription.schema import Sentence

TENSION_WORDS = {
    "suddenly",
    "until",
    "but",
    "then",
    "realized",
    "noticed",
    "heard",
    "screamed",
    "scream",
    "dark",
    "darkness",
    "gone",
    "disappeared",
    "vanished",
    "missing",
    "behind",
    "door",
    "shadow",
    "blood",
    "dead",
    "died",
    "death",
    "knife",
    "gun",
    "fire",
    "trapped",
    "secret",
    "lie",
    "lied",
    "betrayed",
    "stranger",
    "nobody",
    "never",
    "wrong",
    "danger",
    "afraid",
    "fear",
    "scared",
    "run",
    "ran",
    "fell",
    "falling",
    "collapsed",
    "shaking",
    "crack",
    "cracked",
    "alarm",
    "warning",
    "last",
    "final",
    "moment",
    "silence",
    "waiting",
    "watched",
}
CLIFFHANGER_PHRASES = (
    "and then",
    "that's when",
    "that is when",
    "out of nowhere",
    "little did",
    "what happened next",
    "i didn't know",
    "we didn't know",
    "no one knew",
    "nobody knew",
    "before i could",
    "just as",
    "at that moment",
    "turned around",
    "there was something",
    "i saw",
    "we saw",
    "you won't",
    "wait",
    "what if",
    "the truth",
    "it wasn't",
    "was about to",
    "about to",
)
_WORD = re.compile(r"[\w']+", re.UNICODE)


@dataclass
class Suspense:
    score: float  # 0 = calm ending, 1 = strong cliffhanger
    reasons: list[str] = field(default_factory=list)


def sentence_suspense(sentences: list[Sentence], i: int, median_wps: float) -> Suspense:
    """How good is sentence i as the LAST sentence of a part?"""
    sentence = sentences[i]
    text = sentence.text.strip()
    lower = text.lower()
    words = [w.lower() for w in _WORD.findall(text)]
    score, why = 0.0, []

    if text.endswith("?"):
        score += 0.30
        why.append("open question")
    hits = [p for p in CLIFFHANGER_PHRASES if p in lower]
    if hits:
        score += min(0.30, 0.15 * len(hits))
        why.append(f"'{hits[0]}'")
    tension = sorted(set(words) & TENSION_WORDS)
    if tension:
        score += min(0.25, 0.08 * len(tension))
        why.append("tension: " + ", ".join(tension[:3]))
    if text.endswith("!") or text.endswith("..."):
        score += 0.10
        why.append("strong ending")
    if i < len(sentences) - 1:  # a dramatic pause right after
        gap = sentences[i + 1].start - sentence.end
        if gap >= 0.8:
            score += min(0.15, gap / 10)
            why.append(f"pause {gap:.1f}s")
    rate = len(words) / max(sentence.end - sentence.start, 0.1)
    if median_wps and rate > median_wps * 1.25:
        score += 0.10
        why.append("faster speech")
    return Suspense(round(min(score, 1.0), 3), why)


def suspense_scores(sentences: list[Sentence], median_wps: float) -> list[Suspense]:
    return [sentence_suspense(sentences, i, median_wps) for i in range(len(sentences))]
