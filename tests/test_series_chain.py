"""A story that arrives as several video files keeps one numbering and one order."""

from autoreel.database import session_scope
from autoreel.models import Clip, PostStatus, ScheduledPost
from autoreel.publish.publisher import previous_part_post, waiting_for_part
from autoreel.publish.scheduler import as_local, schedule_clips
from autoreel.series.service import chain_name_suggestions, part_offset, series_chain
from tests.planning_helpers import COOKING, CRICKET
from tests.test_series import make_series_video


def _parts(video_id):
    with session_scope() as session:
        clips = session.query(Clip).filter_by(video_id=video_id, kind="sequential").all()
        return sorted(c.part_number for c in clips)


def test_second_video_of_a_series_goes_on_numbering(app_env):
    first = make_series_video(app_env, "Love Ki Century")
    count = len(_parts(first))
    assert _parts(first) == list(range(1, count + 1))
    second = make_series_video(app_env, "love ki century", texts=CRICKET + COOKING)
    assert series_chain(second) == [first, second]
    assert part_offset(second) == count
    assert _parts(second)[0] == count + 1
    other = make_series_video(app_env, "Another Story")
    assert _parts(other)[0] == 1 and series_chain(other) == [other]


def test_second_video_posts_after_the_first_and_waits_for_it(app_env):
    first = make_series_video(app_env, "Love Ki Century")
    a = schedule_clips(first)
    second = make_series_video(app_env, "Love Ki Century", texts=CRICKET + COOKING)
    b = schedule_clips(second)
    assert min(o.when for o in b) > max(o.when for o in a)  # starts after the earlier video
    assert b[0].title.endswith(f"Part {len(a) + 1}")
    # its first part waits while the earlier video's last part is not posted
    assert "Waiting for Part" in (waiting_for_part(b[0].post_id) or "")
    with session_scope() as session:
        for o in a:
            post = session.get(ScheduledPost, o.post_id)
            post.status, post.media_id = PostStatus.PUBLISHED, f"m-{o.post_id}"
    assert waiting_for_part(b[0].post_id) is None
    with session_scope() as session:
        clip_id = session.get(ScheduledPost, b[0].post_id).clip_id
    previous, _ = previous_part_post(clip_id)
    assert previous is not None and previous.id == a[-1].post_id  # "Part N is out" goes there
    assert as_local(b[0].when).tzinfo is not None


def test_only_the_real_last_part_says_the_end(app_env):
    from autoreel.captions.service import get_post

    first = make_series_video(app_env, "Love Ki Century")
    second = make_series_video(app_env, "Love Ki Century", texts=CRICKET + COOKING)
    with session_scope() as session:
        clips = sorted(
            session.query(Clip).filter_by(video_id=second, kind="sequential").all(),
            key=lambda c: c.part_number,
        )
        ids = [c.id for c in clips]
    ctas = [get_post(i).call_to_action.lower() for i in ids]
    assert all("the end" not in c for c in ctas[:-1])  # Part 6, 7...: "Follow for Part N+1"
    assert "the end" in ctas[-1]
    assert f"part {_parts(first)[-1] + 2}" in ctas[0]
    assert first in series_chain(second)


def test_name_suggestions_newest_first(app_env):
    make_series_video(app_env, "Old Story")
    make_series_video(app_env, "New Story")
    make_series_video(app_env, "new story")
    assert chain_name_suggestions("") == ["new story", "Old Story"]
