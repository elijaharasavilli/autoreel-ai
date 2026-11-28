import pytest

from autoreel.planning.boundaries import boundary_strengths
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.enrich import enrich_clip
from autoreel.planning.highlights import select_highlights
from autoreel.planning.schema import DurationRules, PlannedClip
from autoreel.planning.sequential import plan_sequential
from tests.planning_helpers import COOKING, CRICKET, make_context, make_sentences


def test_duration_rules_must_be_in_order():
    with pytest.raises(ValueError):
        DurationRules(min_seconds=60, preferred_seconds=30, max_seconds=90)


def test_topic_change_is_the_strongest_boundary():
    sentences = make_sentences(COOKING + CRICKET)
    vectors = TfidfEmbedder().embed([s.text for s in sentences])
    strengths = boundary_strengths(sentences, vectors)
    assert max(range(len(strengths)), key=strengths.__getitem__) == 5  # cooking -> cricket


def test_pause_and_scene_cut_raise_strength():
    sentences = make_sentences(COOKING, extra_gaps={3: 2.0})
    vectors = TfidfEmbedder().embed([s.text for s in sentences])
    plain = boundary_strengths(sentences, vectors)
    with_scene = boundary_strengths(sentences, vectors, scene_times=[sentences[1].end + 0.1])
    assert plain[2] > plain[1]  # the long pause before sentence 3
    assert with_scene[1] > plain[1]


def test_sequential_covers_everything_and_cuts_at_topic_change():
    ctx = make_context(make_sentences(COOKING + CRICKET))  # 12 x 5 s
    parts = plan_sequential(ctx)

    assert parts[0][0] == 0 and parts[-1][1] == ctx.count - 1
    for (_, last), (next_first, _) in zip(parts, parts[1:], strict=False):
        assert next_first == last + 1  # no gaps, no overlaps, no cut sentences
    for first, last in parts:
        assert ctx.span(first, last) <= ctx.rules.max_seconds
    assert any(last == 5 for _, last in parts)  # a part ends where cricket starts


def test_sequential_handles_long_video_with_variable_part_lengths():
    texts = [f"Point number {i} about topic {i // 7}." for i in range(70)]
    ctx = make_context(make_sentences(texts, seconds=4.0))
    parts = plan_sequential(ctx)
    durations = [ctx.span(a, b) for a, b in parts]
    assert all(d <= ctx.rules.max_seconds for d in durations)
    assert sum(last - first + 1 for first, last in parts) == 70


def test_highlights_do_not_overlap_and_respect_limits():
    ctx = make_context(make_sentences(COOKING + CRICKET))
    chosen = select_highlights(ctx, max_clips=3)
    assert chosen
    for a in chosen:
        assert ctx.rules.min_seconds <= ctx.span(a.first, a.last) <= ctx.rules.max_seconds
        for b in chosen:
            if a is not b:
                assert a.last < b.first or b.last < a.first
    assert chosen == sorted(chosen, key=lambda c: c.score, reverse=True)


def test_highlight_never_starts_with_and():
    texts = COOKING[:3] + ["And this part depends on the previous one."] + CRICKET
    ctx = make_context(make_sentences(texts))
    for cand in select_highlights(ctx, max_clips=5):
        assert not ctx.sentences[cand.first].text.startswith("And")


class FakeLLM:
    model = "fake-llm"

    def __init__(self, reply):
        self.reply = reply

    def chat_json(self, system, user, schema):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _clip(sentences):
    return PlannedClip(
        id="c1",
        kind="highlight",
        first_sentence=0,
        last_sentence=len(sentences) - 1,
        start=0,
        end=10,
        text=" ".join(s.text for s in sentences),
        engagement_score=50,
    )


def test_llm_metadata_is_grounded():
    sentences = make_sentences(COOKING[:3])
    clip = _clip(sentences)
    reply = {
        "title": "Perfect #rice tips",
        "topic": "Cooking",
        "summary": "How to cook rice.",
        "hook_sentence": 99,
        "interest": 8,
    }
    assert enrich_clip(clip, sentences, FakeLLM(reply))
    assert clip.title == "Perfect rice tips"  # hashtag removed
    assert clip.hook == sentences[-1].text  # out-of-range index clamped to a real sentence
    assert clip.engagement_score == pytest.approx(0.8 * 50 + 16)


def test_llm_failure_falls_back_to_simple_titles():
    from autoreel.llm.ollama import LLMError

    sentences = make_sentences(COOKING[:3])
    clip = _clip(sentences)
    assert not enrich_clip(clip, sentences, FakeLLM(LLMError("offline")))
    assert clip.hook == sentences[0].text
    assert clip.title
    assert "metadata_fallback" in clip.quality_flags


def test_hook_is_short_and_uses_real_words():
    from autoreel.planning.enrich import short_hook

    long = "I dug with my hands, I pulled her out by her pajamas and behind us her bed went under"
    hook = short_hook(long)
    assert hook == "I dug with my hands, I pulled her out by her pajamas\u2026" or hook.endswith(
        "\u2026"
    )
    assert len(hook.split()) <= 15
    assert long.startswith(hook.rstrip("\u2026").rstrip(","))
    assert short_hook("Short and sweet.") == "Short and sweet."


def test_hook_never_starts_mid_thought():
    from autoreel.planning.enrich import pick_hook_sentence, short_hook

    sentences = make_sentences(["call us once a day the sky goes dark.", "The town was quiet."])
    assert pick_hook_sentence(sentences, 0) == "The town was quiet."
    only_lower = make_sentences(["digging they said our tunnel was weak."])
    assert short_hook(pick_hook_sentence(only_lower)).startswith("Digging")


# ------------------------------------------------------------------ suspense splitting
def test_cliffhanger_sentences_score_higher():
    from autoreel.planning.suspense import sentence_suspense

    sentences = make_sentences(
        [
            "We had a quiet breakfast together.",
            "Suddenly the lights went out and I heard a scream behind the door?",
        ]
    )
    calm = sentence_suspense(sentences, 0, 2.0)
    tense = sentence_suspense(sentences, 1, 2.0)
    assert tense.score > calm.score + 0.4
    assert "open question" in tense.reasons


def _story(cliff_at):
    texts = []
    for i in range(24):
        if i in cliff_at:
            texts.append(f"Suddenly the door opened and nobody knew what was behind it {i}?")
        else:
            texts.append(f"We walked along the quiet road number {i} in the town.")
    return make_sentences(texts, seconds=9.0, gap=0.2)


def test_suspense_split_ends_parts_on_cliffhangers():
    rules = DurationRules(min_seconds=60, preferred_seconds=90, max_seconds=130)
    cliffs = {7, 15}  # parts of ~74 s and ~74 s if cut there
    ctx = make_context(_story(cliffs), rules)
    parts = plan_sequential(ctx, style="suspense")
    endings = {last for _, last in parts[:-1]}
    assert endings == cliffs
    for first, last in parts:
        assert ctx.span(first, last) <= rules.max_seconds
    topic_parts = plan_sequential(ctx, style="topic")
    assert {last for _, last in topic_parts[:-1]} != cliffs  # topic mode ignores suspense


def test_default_lengths_are_one_and_a_half_to_three_minutes():
    from autoreel.config import Settings

    s = Settings()
    assert (s.clip_min_seconds, s.clip_max_seconds) == (90.0, 180.0)
    assert s.split_style == "suspense"
