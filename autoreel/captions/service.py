"""Create, store and edit Instagram text for the clips of a video."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from autoreel.captions.generator import ClipText, assemble_caption, generate_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.llm.ollama import OllamaClient
from autoreel.models import Clip, ClipPlan, ClipStatus, PostMetadata
from autoreel.render.settings import part_label, settings_from_config
from autoreel.series.service import get_series


class CaptionError(Exception):
    """Captions cannot be made (for example, no clip plan yet)."""


@dataclass
class CaptionResult:
    clip_id: str
    title: str
    status: str  # "created", "kept" (already there / edited by you)
    flags: list[str]


def _target_clips(video_id: str, include_all: bool) -> list[Clip]:
    with session_scope() as session:
        plan = (
            session.query(ClipPlan)
            .filter_by(video_id=video_id)
            .order_by(ClipPlan.created_at.desc())
            .first()
        )
        if plan is None:
            raise CaptionError(f"No clip plan yet. Run: python -m autoreel.cli plan {video_id}")
        clips = [c for c in plan.clips if c.status != ClipStatus.REJECTED]
        if not include_all:
            clips = [c for c in clips if c.status == ClipStatus.APPROVED]
        session.expunge_all()
    return clips


def _episode_label(clip: Clip, total_parts: int, settings: Settings) -> str:
    return part_label(clip.part_number, total_parts, settings_from_config(settings))


@dataclass
class _Context:
    """What every caption of one video shares."""

    client: object
    series: object
    language: str
    guidance: str
    total_parts: int
    summaries: dict
    settings: Settings


def _caption_client(use_llm: bool, llm, settings: Settings, status):
    if not use_llm:
        return None
    client = llm or OllamaClient(settings)
    if llm is None and not client.has_model(settings.ollama_model):
        status(f"Ollama model '{settings.ollama_model}' not available; using simple captions.")
        return None
    return client


def _context(video_id: str, clips, client, settings: Settings, status) -> _Context:
    from autoreel.publish.account import account_for_video, list_accounts

    with session_scope() as session:
        all_parts = session.query(Clip).filter_by(plan_id=clips[0].plan_id, kind="sequential").all()
        total_parts = max((c.part_number or 0 for c in all_parts), default=0)
        summaries = {c.part_number: c.summary for c in all_parts if c.part_number}
    account = account_for_video(video_id, settings)
    guidance = ""
    if settings.learn_from_analytics and client is not None:
        from autoreel.analytics.learning import caption_guidance

        many = len(list_accounts(settings)) > 1
        guidance = caption_guidance(account.key if account and many else None)
        if guidance:
            status("Using lessons from your best Reels")
    return _Context(
        client, get_series(video_id), account.writes_in if account else "en", guidance,
        total_parts, summaries, settings,
    )  # fmt: skip


def _kept_flags(clip_id: str, force: bool) -> list | None:
    """The review flags of a caption to keep as it is (your edit, or not forced), else None."""
    with session_scope() as session:
        existing = session.query(PostMetadata).filter_by(clip_id=clip_id).first()
        has_text = existing is not None and bool(existing.caption.strip())
        if has_text and (existing.edited_by_user or not force):
            return existing.review_flags
    return None


def _write_one(clip: Clip, ctx: _Context):
    from autoreel.captions.locale import follow_next, the_end

    series = ctx.series
    in_series = series is not None and clip.kind == "sequential" and clip.part_number
    if in_series:
        label = f"{series.name} \u2022 Part {clip.part_number}"
        is_last = clip.part_number >= ctx.total_parts
        cta = the_end(ctx.language) if is_last else follow_next(ctx.language, clip.part_number + 1)
    else:
        label = _episode_label(clip, ctx.total_parts, ctx.settings)
        cta = ctx.settings.caption_call_to_action
    text = ClipText(
        transcript=clip.transcript_text,
        title=re.sub(r"^part \d+:\s*", "", clip.title, flags=re.IGNORECASE),
        hook=clip.hook,
        topic=clip.topic,
        summary=clip.summary,
        episode_label=label,
        series_name=series.name if in_series else "",
        series_hashtag=series.hashtag if in_series else "",
        part_number=clip.part_number if in_series else None,
        previous_summary=ctx.summaries.get((clip.part_number or 0) - 1, "") if in_series else "",
        guidance=ctx.guidance,
        language=ctx.language,
    )
    return generate_post(text, llm=ctx.client, cta=cta, limit=ctx.settings.caption_max_hashtags)


def _save_draft(clip_id: str, draft) -> None:
    with session_scope() as session:
        session.query(PostMetadata).filter_by(clip_id=clip_id).delete()
        session.add(
            PostMetadata(
                clip_id=clip_id,
                caption=draft.caption,
                hashtags=draft.hashtags,
                call_to_action=draft.call_to_action,
                category=draft.category,
                description=draft.description,
                thumbnail_text=draft.thumbnail_text,
                episode_label=draft.episode_label,
                review_flags=draft.review_flags,
                generated_by=draft.generated_by,
            )
        )


def generate_captions(
    video_id: str,
    include_all: bool = False,
    use_llm: bool = True,
    force: bool = False,
    llm=None,
    on_status: Callable[[str], None] | None = None,
    settings: Settings | None = None,
) -> list[CaptionResult]:
    settings = settings or get_settings()
    status = on_status or (lambda _m: None)
    clips = _target_clips(video_id, include_all)
    if not clips:
        raise CaptionError("No approved clips. Approve some first, or use --all for every clip.")
    client = _caption_client(use_llm, llm, settings, status)
    ctx = _context(video_id, clips, client, settings, status)
    results = []
    for index, clip in enumerate(clips, 1):
        flags = _kept_flags(clip.id, force)
        if flags is not None:
            results.append(CaptionResult(clip.id, clip.title, "kept", flags))
            continue
        status(f"Writing caption {index}/{len(clips)}: {clip.title[:50]}")
        draft = _write_one(clip, ctx)
        _save_draft(clip.id, draft)
        results.append(CaptionResult(clip.id, clip.title, "created", draft.review_flags))
    return results


def get_post(clip_id: str) -> PostMetadata | None:
    with session_scope() as session:
        post = session.query(PostMetadata).filter_by(clip_id=clip_id).first()
        if post:
            session.expunge(post)
        return post


def posts_for_clips(clip_ids: list[str]) -> dict[str, PostMetadata]:
    with session_scope() as session:
        posts = session.query(PostMetadata).filter(PostMetadata.clip_id.in_(clip_ids)).all()
        session.expunge_all()
    return {p.clip_id: p for p in posts}


def save_post_edit(
    clip_id: str, caption: str, hashtags: list[str], thumbnail_text: str, call_to_action: str
) -> None:
    """Your edits are kept: re-generating captions will not overwrite them."""
    if not caption.strip():
        raise CaptionError("The caption is empty. Write some text before saving.")
    with session_scope() as session:
        post = session.query(PostMetadata).filter_by(clip_id=clip_id).first()
        if post is None:
            post = PostMetadata(clip_id=clip_id, generated_by="you")
            session.add(post)
        post.caption = caption.strip()
        post.hashtags = [t.strip().lstrip("#") for t in hashtags if t.strip().lstrip("#")]
        post.thumbnail_text = thumbnail_text.strip()
        post.call_to_action = call_to_action.strip()
        post.edited_by_user = True
        post.review_flags = []


def final_caption(post: PostMetadata) -> str:
    return assemble_caption(post.caption, post.hashtags, post.call_to_action, post.episode_label)
