from autoreel.captions.generator import (
    ClipText,
    assemble_caption,
    clean_hashtags,
    generate_post,
    normalize_hashtag,
    review_flags,
)
from autoreel.llm.ollama import LLMError

CLIP = ClipText(
    transcript="Grandma dug a tunnel under the town. The sand kept falling from the sky.",
    title="Grandma's Tunnel",
    hook="Grandma dug a tunnel under the town.",
    topic="Survival",
    summary="A grandmother digs a tunnel to survive the falling sand.",
)


class FakeLLM:
    model = "fake-llm"

    def __init__(self, reply):
        self.reply = reply

    def chat_json(self, system, user, schema):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_normalize_hashtag():
    assert normalize_hashtag("#Grandma's tunnel!") == "GrandmasTunnel"
    assert normalize_hashtag("sand") == "sand"
    assert normalize_hashtag("###") == ""


def test_unrelated_and_spam_hashtags_are_removed():
    kept, removed = clean_hashtags(
        ["tunnel", "#fyp", "viral", "CryptoMoney", "SandStorm", "tunnel"], CLIP, "Storytelling", 8
    )
    assert "tunnel" in kept and "SandStorm" in kept
    assert {"fyp", "viral", "CryptoMoney"} <= set(removed)
    assert len([t for t in kept if t.lower() == "tunnel"]) == 1  # no duplicates
    assert len(kept) <= 8


def test_invented_numbers_and_names_are_flagged():
    flags = review_flags("Grandma saved 500 people with help from Michael.", CLIP)
    assert any("500" in f for f in flags)
    assert any("Michael" in f for f in flags)
    assert review_flags("Grandma dug a tunnel under the town.", CLIP) == []


def test_llm_caption_is_cleaned_and_checked():
    reply = {
        "caption": "Grandma dug a tunnel to escape the sand! #wow",
        "description": "A tunnel story.",
        "category": "Storytelling",
        "hashtags": ["tunnel", "grandma", "fyp", "bitcoin"],
        "thumbnail_text": "Grandma's secret tunnel under the whole town today",
    }
    draft = generate_post(CLIP, FakeLLM(reply), cta="Follow for more!", limit=8)
    assert "#wow" not in draft.caption
    assert "fyp" not in draft.hashtags and "bitcoin" not in draft.hashtags
    assert len(draft.thumbnail_text.split()) <= 6
    assert any("removed_unrelated_hashtags" in f for f in draft.review_flags)
    assert draft.generated_by == "fake-llm"


def test_llm_failure_falls_back_to_rules():
    draft = generate_post(CLIP, FakeLLM(LLMError("offline")), cta="Follow!", limit=5)
    assert draft.caption and draft.hashtags
    assert "ai_failed_used_simple_caption" in draft.review_flags


def test_wrong_category_is_replaced():
    reply = {
        "caption": "A tunnel story.",
        "description": "x",
        "category": "Cooking",
        "hashtags": ["tunnel"],
        "thumbnail_text": "Tunnel",
    }
    draft = generate_post(CLIP, FakeLLM(reply))
    assert draft.category != "Cooking"


def test_assembled_caption_respects_instagram_limits():
    text = assemble_caption("x" * 5000, [f"tag{i}" for i in range(50)], "Follow!", "Part 2")
    assert len(text) <= 2200
    assert text.count("#") == 30
    assert text.startswith("Part 2: ")
    short = assemble_caption("Hello there.", ["sand", "#Tunnel"], "Follow for more!")
    assert short == "Hello there.\n\nFollow for more!\n\n#sand #Tunnel"


def test_joined_hashtags_about_the_clip_are_kept():
    clip = ClipText(
        transcript="Sand falls from the sky every night. Grandma buries the tunnel. "
        "Everyone builds higher.",
        title="Sand Falls from Sky",
        hook="Sand falls from the sky.",
        topic="Survival",
        summary="Sand falls and buries the town.",
    )
    kept, removed = clean_hashtags(
        ["sandfallsfromsky", "worldbuilding", "grandmastunnel", "cryptomoney", "every"],
        clip,
        "Storytelling",
        8,
    )
    assert {"sandfallsfromsky", "worldbuilding", "grandmastunnel"} <= set(kept)
    assert "cryptomoney" in removed and "every" in removed


def test_top_up_never_uses_filler_words():
    clip = ClipText(
        transcript="Every one of them said every thing again. The sand fell. The sand rose.",
        title="Sand",
        hook="The sand fell.",
        topic="",
        summary="",
    )
    kept, _ = clean_hashtags([], clip, "Storytelling", 8)
    assert "every" not in kept and "one" not in kept
    assert kept[0] in {"storytelling", "story", "storytime"}
    assert "sand" in kept
