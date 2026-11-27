"""Titles, hooks, topics and summaries for clips.

The local LLM only writes words. It never chooses timestamps, and the hook
is always a real sentence from the clip (chosen by its number), so nothing
shown on screen is invented.
"""

import logging
from collections import Counter

from pydantic import BaseModel, Field, ValidationError

from autoreel.llm.ollama import LLMError
from autoreel.planning.embeddings import keywords as content_words
from autoreel.planning.schema import PlannedClip
from autoreel.transcription.schema import Sentence

log = logging.getLogger(__name__)

MAX_PROMPT_SENTENCES = 40
MAX_SENTENCE_CHARS = 300

SYSTEM_PROMPT = (
    "You write metadata for short social media video clips. "
    "Use ONLY information stated in the transcript. Never invent names, numbers, "
    "places or events. No clickbait, no hashtags, no emojis. Reply with JSON only."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "topic": {"type": "string"},
        "summary": {"type": "string"},
        "hook_sentence": {"type": "integer"},
        "interest": {"type": "integer"},
    },
    "required": ["title", "topic", "summary", "hook_sentence", "interest"],
}


class LLMMetadata(BaseModel):
    title: str = Field(min_length=1)
    topic: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    hook_sentence: int = 0
    interest: int = 5


def _clean(text: str, limit: int) -> str:
    text = " ".join(str(text).replace("#", "").split()).strip(" \"'")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


MAX_HOOK_WORDS = 14


def _capitalize(text: str) -> str:
    for i, ch in enumerate(text):
        if ch.isalpha():
            return text[:i] + ch.upper() + text[i + 1 :]
    return text


def pick_hook_sentence(sentences: list[Sentence], preferred: int = 0) -> str:
    """Use the preferred sentence unless it starts mid-thought; then the first clean one."""
    from autoreel.planning.boundaries import starts_mid_thought

    preferred = min(max(preferred, 0), len(sentences) - 1)
    if not starts_mid_thought(sentences[preferred].text):
        return sentences[preferred].text
    for sentence in sentences:
        if not starts_mid_thought(sentence.text):
            return sentence.text
    return sentences[preferred].text


def short_hook(text: str) -> str:
    """On-screen hooks must be short. Keep the real words, cut at a comma if possible."""
    text = _capitalize(text.strip())
    words = text.split()
    if len(words) <= MAX_HOOK_WORDS:
        return text.strip()
    head = words[:MAX_HOOK_WORDS]
    for k in range(len(head) - 1, 3, -1):
        if head[k].endswith((",", ";", ":")):
            return " ".join(head[: k + 1]).rstrip(",;:") + "\u2026"
    return " ".join(head) + "\u2026"


def build_prompt(sentences: list[Sentence]) -> str:
    lines = [
        f"{i}: {s.text[:MAX_SENTENCE_CHARS]}"
        for i, s in enumerate(sentences[:MAX_PROMPT_SENTENCES])
    ]
    return (
        "Clip transcript (numbered sentences):\n" + "\n".join(lines) + "\n\nReturn JSON with:\n"
        "- title: max 60 characters, describes the clip honestly\n"
        "- topic: 1 to 4 words\n"
        "- summary: one sentence, max 200 characters\n"
        "- hook_sentence: the number of the sentence that grabs attention best\n"
        "- interest: 1 to 10, how engaging this clip is for a general audience"
    )


def fallback_metadata(clip: PlannedClip, sentences: list[Sentence]) -> None:
    """Simple rule-based metadata when the LLM is off or fails."""
    first = sentences[0].text if sentences else clip.text
    words = first.split()
    clip.title = _clean(" ".join(words[:8]) + ("\u2026" if len(words) > 8 else ""), 80)
    top_words = [w for w, _ in Counter(content_words(clip.text)).most_common(3)]
    clip.topic = _clean(" ".join(top_words) or "general", 60)
    clip.summary = _clean(first, 200)
    clip.hook = short_hook(pick_hook_sentence(sentences) if sentences else first)


def enrich_clip(clip: PlannedClip, sentences: list[Sentence], llm=None) -> bool:
    """Fill title/topic/summary/hook. Returns True if the LLM was used."""
    fallback_metadata(clip, sentences)
    if llm is None or not sentences:
        return False
    try:
        raw = llm.chat_json(SYSTEM_PROMPT, build_prompt(sentences), SCHEMA)
        meta = LLMMetadata.model_validate(raw)
    except (LLMError, ValidationError) as exc:
        log.warning("LLM metadata failed for clip %s: %s", clip.id, exc)
        clip.quality_flags.append("metadata_fallback")
        return False

    hook_index = min(max(meta.hook_sentence, 0), min(len(sentences), MAX_PROMPT_SENTENCES) - 1)
    interest = min(max(meta.interest, 1), 10)
    clip.title = _clean(meta.title, 80)
    clip.topic = _clean(meta.topic, 60)
    clip.summary = _clean(meta.summary, 300)
    clip.hook = short_hook(pick_hook_sentence(sentences, hook_index))  # real words only
    clip.engagement_score = round(0.8 * clip.engagement_score + 2.0 * interest, 1)
    clip.explanation.append(f"AI interest rating {interest}/10 (20% of final score)")
    return True
