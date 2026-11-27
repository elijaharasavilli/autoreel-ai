from autoreel.transcription.schema import Segment, Word
from autoreel.transcription.sentences import build_sentences, clean_words, filter_segments


def seg(i, start, end, text, words=None, **kw):
    return Segment(id=i, start=start, end=end, text=text, words=words or [], **kw)


def words(*items):
    """items: (start, end, text)"""
    return [Word(start=s, end=e, text=t) for s, e, t in items]


def test_split_on_punctuation():
    s = seg(
        0,
        0,
        4,
        "Hello there. How are you?",
        words(
            (0.0, 0.5, " Hello"),
            (0.5, 1.0, " there."),
            (1.2, 1.6, " How"),
            (1.6, 1.9, " are"),
            (1.9, 2.4, " you?"),
        ),
    )
    sentences = build_sentences([s])
    assert [x.text for x in sentences] == ["Hello there.", "How are you?"]
    assert sentences[1].start == 1.2 and sentences[1].end == 2.4


def test_sentence_continues_across_segments():
    a = seg(0, 0, 1, "This idea", words((0.0, 0.4, " This"), (0.4, 1.0, " idea")))
    b = seg(1, 1, 2, "works well.", words((1.1, 1.5, " works"), (1.5, 2.0, " well.")))
    sentences = build_sentences([a, b])
    assert len(sentences) == 1
    assert sentences[0].text == "This idea works well."


def test_long_pause_ends_sentence_without_punctuation():
    s = seg(
        0,
        0,
        6,
        "first part second part",
        words(
            (0.0, 0.5, " first"),
            (0.5, 1.0, " part"),
            (4.0, 4.5, " second"),
            (4.5, 5.0, " part"),
        ),
    )
    assert len(build_sentences([s])) == 2


def test_abbreviation_does_not_end_sentence():
    s = seg(
        0,
        0,
        3,
        "Dr. Rao is here.",
        words(
            (0.0, 0.4, " Dr."),
            (0.4, 0.8, " Rao"),
            (0.8, 1.0, " is"),
            (1.0, 1.4, " here."),
        ),
    )
    assert len(build_sentences([s])) == 1


def test_missing_word_times_are_estimated():
    s = seg(0, 10.0, 12.0, "one two three")
    result = clean_words(s)
    assert [w.text.strip() for w in result] == ["one", "two", "three"]
    assert result[0].start == 10.0
    assert abs(result[-1].end - 12.0) < 1e-6


def test_bad_word_times_are_repaired():
    s = seg(0, 0, 2, "a b c", words((0.0, 0.5, " a"), (0.3, 0.2, " b"), (1.0, 1.5, " c")))
    fixed = clean_words(s)
    for previous, current in zip(fixed, fixed[1:], strict=False):
        assert current.start >= previous.end
    assert all(w.end > w.start for w in fixed)


def test_filter_removes_hallucinations_and_repeats():
    segments = [
        seg(0, 0, 1, "Real speech."),
        seg(1, 1, 2, "Real speech."),
        seg(2, 2, 3, "Thanks for watching!", no_speech_prob=0.9, avg_logprob=-1.5),
        seg(3, 3, 4, "More speech."),
    ]
    kept = filter_segments(segments)
    assert [s.text for s in kept] == ["Real speech.", "More speech."]
    assert [s.id for s in kept] == [0, 1]


def test_run_on_speech_is_split_at_the_longest_pause():
    # 30 words over ~15 s with no punctuation; a clear 0.6 s pause after word 12
    items, t = [], 0.0
    for i in range(30):
        items.append((t, t + 0.4, f" word{i}"))
        t += 0.5 + (0.6 if i == 11 else 0.0)
    s = seg(0, 0, t, "run on", words(*items))
    sentences = build_sentences([s])
    assert len(sentences) >= 2
    assert sentences[0].text.split()[-1] == "word11"
    assert all(x.end - x.start <= 10.0 for x in sentences)
