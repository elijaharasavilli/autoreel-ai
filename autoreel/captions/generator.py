"""Write and check the Instagram text for one clip.

The local LLM drafts the words. Then simple rules check them against the
clip's transcript: unrelated hashtags are removed, and numbers or names that
never appear in the clip are flagged so you can review them before posting.
"""

import logging
import re
from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from autoreel.llm.ollama import LLMError
from autoreel.planning.embeddings import STOPWORDS, _stem, keywords, tokenize

log = logging.getLogger(__name__)

INSTAGRAM_CAPTION_LIMIT = 2200
INSTAGRAM_HASHTAG_LIMIT = 30

CATEGORIES = [
    "Education",
    "Entertainment",
    "Storytelling",
    "Motivation",
    "News",
    "Comedy",
    "Lifestyle",
    "Technology",
    "Business",
    "Health",
    "Sports",
    "Other",
]
CATEGORY_TAGS = {
    "Education": ["learning", "education", "knowledge"],
    "Entertainment": ["entertainment"],
    "Storytelling": ["storytelling", "story", "storytime"],
    "Motivation": ["motivation", "mindset", "inspiration"],
    "News": ["news"],
    "Comedy": ["comedy", "funny"],
    "Lifestyle": ["lifestyle"],
    "Technology": ["technology", "tech"],
    "Business": ["business", "entrepreneur"],
    "Health": ["health", "wellness"],
    "Sports": ["sports"],
    "Other": [],
}
SPAM_TAGS = {
    "fyp",
    "foryou",
    "foryoupage",
    "viral",
    "trending",
    "explore",
    "explorepage",
    "followforfollow",
    "follow4follow",
    "like4like",
    "likeforlike",
    "instagood",
    "reels",
    "reelsinstagram",
    "instadaily",
}
# Common words that make weak hashtags (#every, #one, #thing...)
FILLER_WORDS = {
    "every",
    "one",
    "thing",
    "things",
    "something",
    "everything",
    "nothing",
    "going",
    "said",
    "back",
    "even",
    "still",
    "much",
    "many",
    "make",
    "made",
    "take",
    "came",
    "come",
    "went",
    "know",
    "think",
    "want",
    "time",
    "because",
    "about",
    "would",
    "could",
    "should",
    "into",
    "over",
    "only",
    "also",
    "very",
    "each",
    "some",
    "more",
    "most",
    "other",
    "after",
    "before",
    "again",
    "never",
    "always",
    "maybe",
    "here",
    "there",
    "then",
    "than",
    "them",
    "they",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "with",
    "your",
    "yours",
    "ours",
    "first",
    "last",
    "next",
    "same",
    "another",
    "away",
    "around",
    "down",
    "high",
    "long",
}
# Genre words that are fine in compound hashtags even if never spoken (#worldbuilding)
GENRE_WORDS = {
    "story",
    "stories",
    "storytime",
    "storytelling",
    "short",
    "tale",
    "tales",
    "fantasy",
    "animation",
    "animated",
    "world",
    "building",
    "life",
    "fiction",
    "series",
    "part",
    "reels",
    "video",
    "drama",
    "mystery",
    "adventure",
    "family",
    "survival",
    "magic",
}
CLICKBAIT = ("you won't believe", "you wont believe", "gone wrong", "shocking truth", "must watch")

SYSTEM_PROMPT = (
    "You write Instagram captions for short video clips. Use ONLY facts stated in the "
    "transcript. Do not invent names, numbers, places or events. No clickbait. "
    "Write in the same language as the transcript. Reply with JSON only."
)
SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "description": {"type": "string"},
        "category": {"type": "string", "enum": CATEGORIES},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "thumbnail_text": {"type": "string"},
    },
    "required": ["caption", "description", "category", "hashtags", "thumbnail_text"],
}


class LLMCaption(BaseModel):
    caption: str
    description: str = ""
    category: str = "Other"
    hashtags: list[str] = []
    thumbnail_text: str = ""


@dataclass
class ClipText:
    """What we know about the clip, used to write and check the caption."""

    transcript: str
    title: str
    hook: str
    topic: str
    summary: str
    episode_label: str = ""


@dataclass
class PostDraft:
    caption: str
    hashtags: list[str]
    call_to_action: str
    category: str
    description: str
    thumbnail_text: str
    episode_label: str
    review_flags: list[str] = field(default_factory=list)
    generated_by: str = "rules"


_HASHTAG_IN_TEXT = re.compile(r"#\w+", re.UNICODE)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")


def _squash(text: str, limit: int) -> str:
    text = " ".join(str(text).split()).strip(" \"'")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def normalize_hashtag(tag: str) -> str:
    """'#Grandma's tunnel!' -> 'GrandmasTunnel' (letters and digits only)."""
    words = re.findall(r"\w+", tag.replace("'", ""), re.UNICODE)
    if len(words) > 1:
        return "".join(w[:1].upper() + w[1:] for w in words)
    return words[0] if words else ""


def _tag_words(tag: str) -> list[str]:
    parts = _CAMEL.findall(tag) or [tag]
    return [p.lower() for p in parts]


def _splits_into_known_words(text: str, known: set[str], content: set[str]) -> bool:
    """True if e.g. 'sandfallsfromsky' = sand + falls + from + sky, using known words,
    with at least one real content word from the clip."""
    text = text.lower()
    best: list[tuple[bool, bool] | None] = [None] * (len(text) + 1)
    best[0] = (True, False)  # (reachable, used a content word)
    for end in range(1, len(text) + 1):
        for begin in range(max(0, end - 20), end):
            state = best[begin]
            if not state:
                continue
            piece = text[begin:end]
            if len(piece) < 2 and piece not in {"a", "i"}:
                continue
            stem = _stem(piece)
            if piece in known or stem in known:
                hit = state[1] or stem in content or piece in content
                if best[end] is None or (hit and not best[end][1]):
                    best[end] = (True, hit)
    final = best[len(text)]
    return bool(final and final[1])


def clean_hashtags(
    raw: list[str], clip: ClipText, category: str, limit: int
) -> tuple[list[str], list[str]]:
    """Keep hashtags that relate to the clip. Returns (kept, removed)."""
    source = " ".join([clip.transcript, clip.title, clip.topic])
    content = set(tokenize(source))  # stemmed content words of the clip
    known = content | STOPWORDS | GENRE_WORDS | {_stem(w) for w in GENRE_WORDS}
    known |= {w.lower() for w in re.findall(r"\w+", source)}
    category_tags = set(CATEGORY_TAGS.get(category, []))
    kept, removed, seen = [], [], set()
    for item in raw:
        tag = normalize_hashtag(item)
        key = tag.lower()
        if not tag or key in seen or len(tag) > 40:
            continue
        seen.add(key)
        words = [w for w in _tag_words(tag) if w not in STOPWORDS]
        related = (
            key in category_tags
            or any(t in content for w in words for t in tokenize(w))
            or _splits_into_known_words(key, known, content)
        )
        if key in SPAM_TAGS or key in FILLER_WORDS or not related:
            removed.append(tag)
            continue
        kept.append(tag)

    # Top up: genre tags first, then strong words the clip repeats (no filler).
    counts = Counter(w for w in keywords(clip.transcript) if len(w) >= 4 and w not in FILLER_WORDS)
    extras = list(CATEGORY_TAGS.get(category, []))
    extras += [w for w, n in counts.most_common(10) if n >= 2]
    extras += [w for w, n in counts.most_common(10) if n < 2]
    for word in extras:
        if len(kept) >= max(3, min(limit, 5)):
            break
        if word.lower() not in seen and word.lower() not in SPAM_TAGS:
            kept.append(word)
            seen.add(word.lower())
    return kept[:limit], removed


def review_flags(text: str, clip: ClipText) -> list[str]:
    """Things a person should double-check before posting."""
    flags = []
    source = " ".join([clip.transcript, clip.title]).lower()
    numbers = {n for n in _NUMBER.findall(text) if n not in source}
    if numbers:
        flags.append(f"check_numbers: {', '.join(sorted(numbers))}")
    names = set()
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        for word in sentence.split()[1:]:  # skip the first word of each sentence
            clean = word.strip(".,!?:;\"'()")
            if clean[:1].isupper() and clean.lower() not in source and len(clean) > 2:
                names.add(clean)
    if names:
        flags.append(f"check_names: {', '.join(sorted(names))}")
    if any(phrase in text.lower() for phrase in CLICKBAIT):
        flags.append("clickbait_wording")
    return flags


def _keyword_category(clip: ClipText) -> str:
    text = f"{clip.topic} {clip.title}".lower()
    for category in CATEGORIES:
        if category.lower() in text or any(t in text for t in CATEGORY_TAGS[category]):
            return category
    return "Other"


def fallback_draft(clip: ClipText, cta: str, limit: int) -> PostDraft:
    caption = _squash(
        f"{clip.hook} {clip.summary}" if clip.summary not in clip.hook else clip.hook, 300
    )
    category = _keyword_category(clip)
    tags, _ = clean_hashtags([], clip, category, limit)
    return PostDraft(
        caption=caption,
        hashtags=tags,
        call_to_action=cta,
        category=category,
        description=_squash(clip.summary or clip.hook, 200),
        thumbnail_text=_squash(" ".join(clip.title.split()[:5]), 40),
        episode_label=clip.episode_label,
        review_flags=[],
        generated_by="rules",
    )


def build_prompt(clip: ClipText) -> str:
    return (
        f"Clip title: {clip.title}\nTopic: {clip.topic}\n\n"
        f"Clip transcript:\n{clip.transcript[:4000]}\n\n"
        "Return JSON with:\n"
        "- caption: 1 to 3 short sentences that make people want to watch, true to the transcript, "
        "no hashtags\n"
        "- description: one plain sentence describing the clip\n"
        f"- category: one of {', '.join(CATEGORIES)}\n"
        "- hashtags: 5 to 10 hashtags about the clip's subject, without the # sign\n"
        "- thumbnail_text: 2 to 5 punchy words for the cover image"
    )


def generate_post(clip: ClipText, llm=None, cta: str = "", limit: int = 8) -> PostDraft:
    """Draft with the LLM when available, otherwise with simple rules. Always checked."""
    if llm is None:
        return fallback_draft(clip, cta, limit)
    try:
        raw = llm.chat_json(SYSTEM_PROMPT, build_prompt(clip), SCHEMA)
        draft = LLMCaption.model_validate(raw)
    except (LLMError, ValidationError) as exc:
        log.warning("Caption generation failed, using rules: %s", exc)
        result = fallback_draft(clip, cta, limit)
        result.review_flags.append("ai_failed_used_simple_caption")
        return result

    category = draft.category if draft.category in CATEGORIES else _keyword_category(clip)
    caption = _squash(_HASHTAG_IN_TEXT.sub("", draft.caption), 600)
    tags, removed = clean_hashtags(draft.hashtags, clip, category, limit)
    flags = review_flags(f"{caption} {draft.description}", clip)
    if removed:
        flags.append(f"removed_unrelated_hashtags: {', '.join(removed[:8])}")
    return PostDraft(
        caption=caption or fallback_draft(clip, cta, limit).caption,
        hashtags=tags,
        call_to_action=cta,
        category=category,
        description=_squash(draft.description, 300),
        thumbnail_text=_squash(" ".join(draft.thumbnail_text.split()[:6]), 60),
        episode_label=clip.episode_label,
        review_flags=flags,
        generated_by=getattr(llm, "model", "llm"),
    )


def assemble_caption(
    caption: str, hashtags: list[str], call_to_action: str = "", episode_label: str = ""
) -> str:
    """The exact text that will be posted, within Instagram's limits."""
    tags = [f"#{normalize_hashtag(t)}" for t in hashtags if normalize_hashtag(t)]
    tags = tags[:INSTAGRAM_HASHTAG_LIMIT]
    top = f"{episode_label}: {caption}" if episode_label else caption
    blocks = [top.strip()]
    if call_to_action.strip():
        blocks.append(call_to_action.strip())
    tag_block = " ".join(tags)
    budget = INSTAGRAM_CAPTION_LIMIT - len(tag_block) - 2
    body = "\n\n".join(blocks)
    if len(body) > budget:
        body = body[: max(budget - 1, 0)].rstrip() + "\u2026"
    return f"{body}\n\n{tag_block}".strip()
