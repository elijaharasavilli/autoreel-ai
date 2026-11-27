"""Clean up model output and turn it into complete, timestamped sentences."""

from autoreel.transcription.schema import Segment, Sentence, Word

SENTENCE_ENDINGS = (".", "?", "!", "\u0964", "\u0965", "\u3002", "\uff1f", "\uff01")
ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "prof.", "st.", "vs.", "etc.", "e.g.", "i.e.", "no."}

PAUSE_SPLIT_SECONDS = 1.2  # a long pause ends a sentence even without punctuation
MAX_SENTENCE_SECONDS = 25.0  # absolute limit for one sentence
SOFT_MAX_SECONDS = 10.0  # longer "sentences" are split at their best natural pause
CLAUSE_ENDINGS = (",", ";", ":", "\u2014")
MIN_WORD_SECONDS = 0.02


def filter_segments(segments: list[Segment]) -> list[Segment]:
    """Drop likely hallucinations and exact repeats, then renumber."""
    kept: list[Segment] = []
    for seg in segments:
        if not seg.text.strip():
            continue
        if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
            continue  # model was guessing over silence or noise
        if kept and seg.text.strip().lower() == kept[-1].text.strip().lower():
            continue  # repeated line, a common Whisper glitch
        kept.append(seg)
    return [seg.model_copy(update={"id": i}) for i, seg in enumerate(kept)]


def _synthesize_words(seg: Segment) -> list[Word]:
    """Fallback when word timings are missing: share the time by word length."""
    tokens = seg.text.split()
    if not tokens:
        return []
    total_chars = sum(len(t) for t in tokens)
    duration = max(seg.end - seg.start, MIN_WORD_SECONDS * len(tokens))
    words, cursor = [], seg.start
    for i, token in enumerate(tokens):
        share = duration * len(token) / total_chars
        words.append(
            Word(start=cursor, end=cursor + share, text=(" " if i else "") + token, probability=0.0)
        )
        cursor += share
    return words


def clean_words(seg: Segment) -> list[Word]:
    """Make word timings safe: in order, never overlapping, never negative."""
    if not seg.words:
        return _synthesize_words(seg)
    cleaned: list[Word] = []
    previous_end = seg.start
    for word in sorted(seg.words, key=lambda w: w.start):
        if not word.text.strip():
            continue
        start = max(word.start, previous_end)
        end = max(word.end, start + MIN_WORD_SECONDS)
        cleaned.append(word.model_copy(update={"start": start, "end": end}))
        previous_end = end
    return cleaned or _synthesize_words(seg)


def _ends_sentence(word: Word) -> bool:
    text = word.text.strip()
    return text.endswith(SENTENCE_ENDINGS) and text.lower() not in ABBREVIATIONS


def split_run_on(words: list[Word]) -> list[list[Word]]:
    """Fast speech is sometimes transcribed with no full stops.

    Split such long runs where the speaker pauses longest (a comma adds a bonus),
    keeping at least two words in every piece.
    """
    duration = words[-1].end - words[0].start
    if duration <= SOFT_MAX_SECONDS or len(words) < 6:
        return [words]
    best_k, best_score = None, 0.0
    for k in range(2, len(words) - 1):
        gap = words[k].start - words[k - 1].end
        score = gap + (0.3 if words[k - 1].text.strip().endswith(CLAUSE_ENDINGS) else 0.0)
        if score > best_score:
            best_k, best_score = k, score
    if best_k is None:
        if duration <= MAX_SENTENCE_SECONDS:
            return [words]  # no pause anywhere: leave it whole
        best_k = len(words) // 2
    return split_run_on(words[:best_k]) + split_run_on(words[best_k:])


def _make_sentence(index: int, words: list[Word]) -> Sentence:
    text = " ".join("".join(w.text for w in words).split())
    return Sentence(id=index, start=words[0].start, end=words[-1].end, text=text, words=words)


def build_sentences(segments: list[Segment]) -> list[Sentence]:
    words = [w for seg in segments for w in clean_words(seg)]
    sentences: list[Sentence] = []
    current: list[Word] = []

    def flush() -> None:
        if current:
            for piece in split_run_on(current.copy()):
                sentences.append(_make_sentence(len(sentences), piece))
            current.clear()

    for word in words:
        if current:
            long_pause = word.start - current[-1].end >= PAUSE_SPLIT_SECONDS
            too_long = word.end - current[0].start > MAX_SENTENCE_SECONDS
            if long_pause or too_long:
                flush()
        current.append(word)
        if _ends_sentence(word):
            flush()
    flush()
    return sentences
