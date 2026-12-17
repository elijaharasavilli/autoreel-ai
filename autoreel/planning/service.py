"""Build a clip plan for a transcribed video and save it."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.jobs import update_active_job
from autoreel.llm.ollama import OllamaClient
from autoreel.media.scenes import detect_scenes
from autoreel.media.tools import MediaError
from autoreel.models import Clip, ClipPlan, JobStatus, ProcessingMode, Video, new_id
from autoreel.planning.boundaries import boundary_strengths
from autoreel.planning.embeddings import get_embedder, safe_embed
from autoreel.planning.enrich import enrich_clip
from autoreel.planning.highlights import default_max_clips, select_highlights
from autoreel.planning.schema import DurationRules, PlannedClip, PlanningError
from autoreel.planning.scoring import PlanContext, score_clip
from autoreel.planning.sequential import plan_sequential
from autoreel.planning.suspense import sentence_suspense
from autoreel.transcription.engine import TranscriptionError
from autoreel.transcription.service import load_transcript

log = logging.getLogger(__name__)

StatusCallback = Callable[[str], None]


@dataclass
class PlanResult:
    plan_id: str
    clips: list[PlannedClip]
    embedder: str
    llm_model: str | None
    warnings: list[str] = field(default_factory=list)


def rules_from_settings(settings: Settings) -> DurationRules:
    return DurationRules(
        min_seconds=settings.clip_min_seconds,
        preferred_seconds=settings.clip_preferred_seconds,
        max_seconds=settings.clip_max_seconds,
        hard_max_seconds=settings.clip_hard_max_seconds,
    )


def rules_for_video(video_id: str, settings: Settings) -> DurationRules:
    """The account's own part lengths (e.g. 18-22 minutes on YouTube), else the defaults."""
    rules = rules_from_settings(settings)
    try:
        from autoreel.publish.account import account_for_video

        account = account_for_video(video_id, settings)
    except Exception:  # no accounts yet, or an older database
        account = None
    if account is None or not account.clip_max_seconds:
        return rules
    low = account.clip_min_seconds or rules.min_seconds
    high = account.clip_max_seconds
    preferred = account.clip_preferred_seconds or (low + high) / 2
    low, preferred = min(low, high), min(max(preferred, low), high)
    return DurationRules(
        min_seconds=low, preferred_seconds=preferred, max_seconds=high, hard_max_seconds=high
    )


def _load_scenes(video_path: Path, cache: Path, status: StatusCallback) -> list[float]:
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    status("Detecting scene changes...")
    scenes = detect_scenes(video_path)
    cache.write_text(json.dumps(scenes), encoding="utf-8")
    return scenes


def _make_clip(ctx: PlanContext, kind: str, first: int, last: int, **extra) -> PlannedClip:
    score, confidence, explanation, flags = score_clip(ctx, first, last)
    start, end = ctx.clip_times(first, last)
    return PlannedClip(
        id=new_id(),
        kind=kind,
        first_sentence=first,
        last_sentence=last,
        start=start,
        end=end,
        text=ctx.text(first, last),
        engagement_score=score,
        confidence=confidence,
        explanation=explanation,
        quality_flags=flags,
        **extra,
    )


def _mark_overlaps(clips: list[PlannedClip]) -> None:
    """In hybrid mode, the same moment can be in a Part and a highlight.

    We record it so the publisher can avoid posting the same footage twice.
    """
    for a in clips:
        for b in clips:
            if a.id != b.id and a.start < b.end and b.start < a.end:
                a.overlaps.append(b.id)
        if a.overlaps and "reuses_footage" not in a.quality_flags:
            a.quality_flags.append("reuses_footage")


def plan_clips(
    video_id: str,
    mode: ProcessingMode,
    rules: DurationRules | None = None,
    max_clips: int | None = None,
    use_llm: bool = True,
    use_scenes: bool = True,
    embedder=None,
    llm=None,
    on_status: StatusCallback | None = None,
    settings: Settings | None = None,
    split_style: str | None = None,
) -> PlanResult:
    settings = settings or get_settings()
    split_style = split_style or settings.split_style
    rules = rules or rules_for_video(video_id, settings)
    status = on_status or (lambda _msg: None)
    warnings: list[str] = []

    with session_scope() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise PlanningError(f"No video with ID {video_id}")
        video_path = Path(video.stored_path)

    try:
        transcript = load_transcript(video_id, settings)
    except TranscriptionError as exc:
        raise PlanningError(str(exc)) from exc
    sentences = transcript.sentences
    if not sentences:
        raise PlanningError("The transcript has no speech, so there is nothing to plan.")

    update_active_job(video_id, status=JobStatus.RUNNING, current_stage="planning", progress=0.0)
    try:
        scenes: list[float] = []
        if use_scenes:
            try:
                cache = settings.work_dir / video_id / "scenes.json"
                scenes = _load_scenes(video_path, cache, status)
            except (MediaError, OSError) as exc:
                warnings.append(f"Scene detection skipped: {exc}")

        status("Measuring topic changes...")
        embedder = embedder or get_embedder(settings)
        vectors, embedder_name = safe_embed(embedder, [s.text for s in sentences])
        if embedder_name == "tfidf":
            warnings.append(
                "Using basic word matching for topics. For better results run: "
                f"ollama pull {settings.embedding_model}"
            )

        ctx = PlanContext(
            sentences=sentences,
            strengths=boundary_strengths(sentences, vectors, scenes),
            vectors=vectors,
            rules=rules,
            duration=transcript.duration,
        )

        clips: list[PlannedClip] = []
        if mode in (ProcessingMode.SEQUENTIAL, ProcessingMode.HYBRID):
            parts = plan_sequential(ctx, style=split_style)
            from autoreel.series.service import part_offset

            offset = part_offset(video_id)  # a second video of a series goes on: Part 6, 7...
            for number, (first, last) in enumerate(parts, offset + 1):
                clip = _make_clip(ctx, "sequential", first, last, part_number=number)
                if split_style == "suspense" and number < offset + len(parts):
                    ending = sentence_suspense(sentences, last, ctx.median_wps)
                    why = ", ".join(ending.reasons) or "no clear cliffhanger here"
                    clip.explanation.append(f"Ends with suspense {ending.score:.2f}/1 ({why})")
                clips.append(clip)
        if mode in (ProcessingMode.HIGHLIGHTS, ProcessingMode.HYBRID):
            limit = max_clips or default_max_clips(transcript.duration)
            for rank, cand in enumerate(select_highlights(ctx, limit), 1):
                clips.append(_make_clip(ctx, "highlight", cand.first, cand.last, rank=rank))
        if not clips:
            raise PlanningError("No clips could be planned with these length rules.")
        _mark_overlaps(clips)

        llm_model = None
        if use_llm:
            client = llm or OllamaClient(settings)
            if llm is not None or client.has_model(settings.ollama_model):
                llm_model = getattr(client, "model", "custom")
                used_any = False
                for k, clip in enumerate(clips, 1):
                    status(f"Writing titles with AI ({k}/{len(clips)})...")
                    part = sentences[clip.first_sentence : clip.last_sentence + 1]
                    used_any |= enrich_clip(clip, part, client)
                    update_active_job(video_id, progress=k / len(clips))
                if not used_any:
                    warnings.append("The AI model did not return usable titles; used simple ones.")
            else:
                warnings.append(
                    f"Ollama model '{settings.ollama_model}' not available; used simple titles."
                )
                use_llm = False
        if not use_llm:
            for clip in clips:
                enrich_clip(clip, sentences[clip.first_sentence : clip.last_sentence + 1], None)

        for clip in clips:
            if clip.kind == "sequential":
                clip.title = f"Part {clip.part_number}: {clip.title}"

        rules_saved = rules.model_copy()
        plan_id = _save_plan(
            video_id, mode, rules_saved, embedder_name, llm_model, clips, settings, split_style
        )
    except Exception as exc:
        update_active_job(video_id, status=JobStatus.FAILED, error_message=str(exc)[:1000])
        raise

    update_active_job(video_id, status=JobStatus.PENDING, current_stage="planned", progress=1.0)
    return PlanResult(plan_id, clips, embedder_name, llm_model, warnings)


def _save_plan(
    video_id, mode, rules, embedder_name, llm_model, clips, settings, split_style="topic"
) -> str:
    with session_scope() as session:
        plan = ClipPlan(
            id=new_id(),
            video_id=video_id,
            mode=mode,
            rules=rules.model_dump() | {"split_style": split_style},
            embedder=embedder_name,
            llm_model=llm_model,
        )
        for c in clips:
            plan.clips.append(
                Clip(
                    id=c.id,
                    video_id=video_id,
                    kind=c.kind,
                    part_number=c.part_number,
                    rank=c.rank,
                    start=c.start,
                    end=c.end,
                    duration=c.duration,
                    title=c.title,
                    hook=c.hook,
                    topic=c.topic,
                    summary=c.summary,
                    transcript_text=c.text,
                    engagement_score=c.engagement_score,
                    confidence=c.confidence,
                    explanation=c.explanation,
                    quality_flags=c.quality_flags,
                    overlaps=c.overlaps,
                )
            )
        session.add(plan)
        plan_id = plan.id

    out = settings.work_dir / video_id / "clip_plan.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "plan_id": plan_id,
        "mode": mode.value,
        "rules": rules.model_dump(),
        "embedder": embedder_name,
        "llm_model": llm_model,
        "clips": [c.model_dump() | {"duration": c.duration} for c in clips],
    }
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return plan_id


def latest_plan_clips(video_id: str) -> tuple[ClipPlan | None, list[Clip]]:
    with session_scope() as session:
        plan = (
            session.query(ClipPlan)
            .filter_by(video_id=video_id)
            .order_by(ClipPlan.created_at.desc())
            .first()
        )
        if plan is None:
            return None, []
        clips = list(plan.clips)
        session.expunge_all()
        return plan, clips
