from autoreel.render.settings import RenderSettings
from autoreel.render.subtitles import build_ass, clip_words, escape, group_captions
from autoreel.transcription.schema import Word


def words_at(start, texts, step=0.4):
    return [
        Word(start=start + i * step, end=start + i * step + 0.35, text=" " + t)
        for i, t in enumerate(texts)
    ]


def test_words_are_shifted_to_clip_time():
    words = words_at(10.0, ["a", "b", "c"]) + words_at(20.0, ["outside"])
    inside = clip_words(words, start=10.0, end=12.0)
    assert [w.text for w in inside] == ["a", "b", "c"]
    assert inside[0].start == 0.0


def test_captions_are_short_and_never_overlap():
    words = words_at(0, [f"w{i}" for i in range(13)])
    captions = group_captions(words)
    assert all(len(c.words) <= 5 for c in captions)
    for a, b in zip(captions, captions[1:], strict=False):
        assert a.end <= b.start


def test_sentence_end_starts_a_new_caption():
    captions = group_captions(words_at(0, ["Hello", "there.", "New", "line"]))
    assert [len(c.words) for c in captions] == [2, 2]


def test_ass_highlights_each_word_and_shows_hook():
    rs = RenderSettings(width=540, height=960, theme="bold")
    ass = build_ass(
        words_at(0, ["Big", "news", "today."]), 5.0, rs, hook="Big news", label="Part 1"
    )
    assert "PlayResX: 540" in ass and "PlayResY: 960" in ass
    assert ass.count(",Caption,") == 3  # one event per highlighted word
    assert "\\1c&H0000FFFF&" in ass
    assert "Part 1 \u2022 Big news" in ass


def test_theme_none_without_hook_returns_nothing():
    rs = RenderSettings(theme="none", show_hook=False)
    assert build_ass(words_at(0, ["hi"]), 2.0, rs) is None


def test_escape_removes_ass_commands():
    assert escape("{\\b1}hack") == "(\u29f5b1)hack"


def test_follow_for_more_at_the_end():
    rs = RenderSettings(width=540, height=960, cta_text="Follow for more", cta_seconds=2.5)
    ass = build_ass(words_at(0, ["Hi"]), 30.0, rs)
    assert "0:00:27.50,0:00:30.00,CTA,,0,0,0,,Follow for more" in ass
    assert "Style: CTA," in ass  # the event must have a matching style
    off = RenderSettings(cta_text="", show_hook=False, theme="none")
    assert build_ass(words_at(0, ["Hi"]), 30.0, off) is None


def test_part_labels_auto_rules():
    from autoreel.render.settings import part_label

    auto = RenderSettings()
    assert part_label(1, 3, auto) == ""  # first part: no label
    assert part_label(2, 3, auto) == "Part 2"
    assert part_label(2, 9, auto) == ""  # long series: no labels
    assert part_label(None, 3, auto) == ""  # highlights never get a label
    assert part_label(1, 3, RenderSettings(part_labels="always")) == "Part 1"
    assert part_label(3, 3, RenderSettings(part_labels="never")) == ""
