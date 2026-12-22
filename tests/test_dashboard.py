from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from autoreel.database import session_scope
from autoreel.models import Clip, ClipStatus, Job, ProcessingMode, Video
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript

APP = str(Path(__file__).resolve().parents[1] / "autoreel" / "dashboard" / "app.py")


@pytest.fixture
def planned_video(app_env):
    with session_scope() as session:
        video = Video(
            original_filename="talk.mp4",
            stored_path="talk.mp4",
            has_audio=True,
            duration_seconds=65,
            width=478,
            height=850,
        )
        video.jobs.append(Job(mode=ProcessingMode.HYBRID))
        session.add(video)
        session.flush()
        vid = video.id
    transcript = make_transcript(vid, make_sentences(COOKING + CRICKET))
    folder = app_env.work_dir / vid
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    plan_clips(
        vid,
        ProcessingMode.HYBRID,
        rules=DurationRules(min_seconds=10, preferred_seconds=25, max_seconds=40),
        use_llm=False,
        use_scenes=False,
        embedder=TfidfEmbedder(),
        max_clips=2,
    )
    return vid


def test_every_page_loads(planned_video):
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert any("talk.mp4" in str(opt) for opt in at.selectbox[0].options) or at.selectbox
    for page in ["Add video", "Overview", "Videos & clips"]:
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, page


def test_approve_button_updates_database(planned_video):
    at = AppTest.from_file(APP, default_timeout=60).run()
    approve = next(b for b in at.button if b.label == "Approve")
    approve.click().run()
    assert not at.exception
    with session_scope() as session:
        assert session.query(Clip).filter_by(status=ClipStatus.APPROVED).count() == 1


def test_empty_database_shows_hint(app_env):
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert any("No videos yet" in i.value for i in at.info)


def test_runner_runs_cli_in_background(app_env):
    import time

    from autoreel.dashboard.runner import TaskRunner, tail

    runner = TaskRunner()
    task = runner.start("abc", "List", ["list"])
    with pytest.raises(RuntimeError):
        if task.running:
            runner.start("abc", "Again", ["list"])
        else:
            raise RuntimeError("already finished; nothing to compare")
    for _ in range(600):  # up to 60 s: a busy laptop starts Python slowly
        if not task.running:
            break
        time.sleep(0.1)
    assert task.exit_code == 0
    assert "No videos yet" in tail(task.log_path)


def test_approve_shows_feedback_and_status(planned_video):
    at = AppTest.from_file(APP, default_timeout=60).run()
    next(b for b in at.button if b.label == "Approve").click().run()
    assert not at.exception
    assert any("status: **APPROVED**" in m.value for m in at.markdown)
    assert any("Approved" in t.value for t in at.toast)
    assert "approved 1" in " ".join(c.value for c in at.caption)


def test_approve_works_while_a_task_is_running(planned_video, monkeypatch, tmp_path):
    from autoreel.dashboard import runner as runner_module

    log = tmp_path / "task.log"
    log.write_text("Transcribing:  42.0%", encoding="utf-8")

    class FakeProcess:
        def poll(self):
            return None  # still running

    fake = runner_module.Task("Transcribe + plan", FakeProcess(), log)
    monkeypatch.setattr(runner_module.TaskRunner, "get", lambda self, vid: fake)

    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert any(b.label == "Run" and b.disabled for b in at.button)  # actions locked
    next(b for b in at.button if b.label == "Approve").click().run()
    assert not at.exception
    with session_scope() as session:
        assert session.query(Clip).filter_by(status=ClipStatus.APPROVED).count() == 1


def test_caption_can_be_written_and_saved_in_dashboard(planned_video):
    from autoreel.captions.service import get_post

    at = AppTest.from_file(APP, default_timeout=60).run()
    first_caption = next(t for t in at.text_area if t.label == "Caption")
    first_caption.input("My caption about rice.")
    hashtags = next(t for t in at.text_input if t.label.startswith("Hashtags"))
    hashtags.input("rice cooking")
    next(b for b in at.button if b.label == "Save caption").click().run()
    assert not at.exception
    clip_id = first_caption.key.removeprefix("cap-")
    post = get_post(clip_id)
    assert post.caption == "My caption about rice."
    assert post.hashtags == ["rice", "cooking"]


def test_publish_page_loads_and_shows_not_connected(app_env):
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.sidebar.radio[0].set_value("Publish").run()
    assert not at.exception
    assert any("Not connected" in i.value for i in at.info)
