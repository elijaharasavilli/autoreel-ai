import pytest

from autoreel.captions.service import (
    CaptionError,
    final_caption,
    generate_captions,
    get_post,
    save_post_edit,
)
from autoreel.database import session_scope
from autoreel.models import Clip, ClipStatus, Job, ProcessingMode, Video
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript


@pytest.fixture
def video_id(app_env):
    with session_scope() as session:
        video = Video(original_filename="talk.mp4", stored_path="talk.mp4", has_audio=True)
        video.jobs.append(Job(mode=ProcessingMode.SEQUENTIAL))
        session.add(video)
        session.flush()
        vid = video.id
    transcript = make_transcript(vid, make_sentences(COOKING + CRICKET))
    folder = app_env.work_dir / vid
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    plan_clips(
        vid,
        ProcessingMode.SEQUENTIAL,
        rules=DurationRules(min_seconds=10, preferred_seconds=25, max_seconds=40),
        use_llm=False,
        use_scenes=False,
        embedder=TfidfEmbedder(),
    )
    return vid


def test_needs_approved_clips_unless_all(video_id):
    with pytest.raises(CaptionError, match="No approved clips"):
        generate_captions(video_id, use_llm=False)
    results = generate_captions(video_id, include_all=True, use_llm=False)
    assert results and all(r.status == "created" for r in results)


def test_part_labels_follow_the_auto_rule(video_id):
    generate_captions(video_id, include_all=True, use_llm=False)
    with session_scope() as session:
        clips = session.query(Clip).order_by(Clip.part_number).all()
        ids = [(c.id, c.part_number) for c in clips]
    for clip_id, number in ids:
        post = get_post(clip_id)
        expected = "" if number == 1 else f"Part {number}"
        assert post.episode_label == expected
        assert final_caption(post).startswith(f"{expected}: " if expected else post.caption[:10])


def test_user_edits_are_never_overwritten(video_id):
    generate_captions(video_id, include_all=True, use_llm=False)
    with session_scope() as session:
        clip_id = session.query(Clip).first().id
    save_post_edit(clip_id, "My own caption", ["#cooking", "rice"], "Cover", "Follow me!")
    generate_captions(video_id, include_all=True, use_llm=False, force=True)
    post = get_post(clip_id)
    assert post.caption == "My own caption"
    assert post.hashtags == ["cooking", "rice"]
    assert final_caption(post).endswith("#cooking #rice")


def test_approved_only_by_default(video_id):
    with session_scope() as session:
        clip = session.query(Clip).first()
        clip.status = ClipStatus.APPROVED
        chosen = clip.id
    results = generate_captions(video_id, use_llm=False)
    assert [r.clip_id for r in results] == [chosen]


def test_empty_caption_is_replaced_and_cannot_be_saved(video_id):
    from autoreel.models import PostMetadata

    with session_scope() as session:
        clip_id = session.query(Clip).first().id
        session.add(PostMetadata(clip_id=clip_id, caption="", hashtags=[], edited_by_user=True))
    with pytest.raises(CaptionError, match="empty"):
        save_post_edit(clip_id, "   ", [], "", "")
    results = {
        r.clip_id: r.status for r in generate_captions(video_id, include_all=True, use_llm=False)
    }
    assert results[clip_id] == "created"
    assert get_post(clip_id).caption.strip()
