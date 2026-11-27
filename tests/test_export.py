from datetime import UTC, datetime

from autoreel.transcription.export import caption_cues, format_timestamp, to_srt, to_vtt
from autoreel.transcription.schema import Sentence, Transcript, Word


def make_transcript(sentences):
    return Transcript(
        video_id="v1",
        language="en",
        language_probability=0.99,
        model="fake",
        duration=60,
        created_at=datetime.now(UTC),
        segments=[],
        sentences=sentences,
    )


def test_format_timestamp():
    assert format_timestamp(0) == "00:00:00,000"
    assert format_timestamp(3725.5) == "01:02:05,500"
    assert format_timestamp(1.25, ".") == "00:00:01.250"


def test_srt_and_vtt_format():
    w = [Word(start=1.0, end=1.5, text=" Hello"), Word(start=1.5, end=2.0, text=" world.")]
    t = make_transcript([Sentence(id=0, start=1.0, end=2.0, text="Hello world.", words=w)])
    assert to_srt(t) == "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n"
    assert to_vtt(t).startswith("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello world.")


def test_long_sentence_becomes_several_short_captions():
    w = [Word(start=i * 0.5, end=i * 0.5 + 0.4, text=" word") for i in range(40)]
    t = make_transcript([Sentence(id=0, start=0, end=20, text="word " * 40, words=w)])
    cues = caption_cues(t)
    assert len(cues) > 1
    assert all(len(text) <= 84 for _, _, text in cues)
    for (_, end, _), (next_start, _, _) in zip(cues, cues[1:], strict=False):
        assert end <= next_start  # captions never overlap
