"""The web page must show what the real planner does: same data, same cuts in JavaScript."""

import json
import random
import shutil
import subprocess

import pytest

from scripts.build_page import PAGE, data_js, plan

STORY = (PAGE / "story.txt").read_text(encoding="utf-8")


def mixed_story(seed: int) -> str:
    """A new text from the story's own sentences, with questions, dots and odd lengths."""
    rng = random.Random(seed)
    sentences = STORY.replace("\n", " ").replace("?", "?|").replace(".", ".|").split("|")
    picked = [s.strip() for s in rng.sample(sentences, rng.randint(5, 88)) if s.strip()]
    ends = ["!", "...", ",", "", "?"]
    picked = [s[:-1] + rng.choice(ends) if rng.random() < 0.2 else s for s in picked]
    paragraphs, i = [], 0
    while i < len(picked):
        n = rng.randint(1, 9)
        paragraphs.append(" ".join(picked[i : i + n]))
        i += n
    return "\n\n".join(paragraphs)


def in_javascript(texts: list[str]) -> list[dict]:
    code = (
        "for (const f of ['data.js','planner.js'])"
        " (0,eval)(require('fs').readFileSync(process.argv[1]+'/'+f,'utf8'));"
        "const t=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        "process.stdout.write(JSON.stringify(t.map(planStory)));"
    )
    run = subprocess.run(
        ["node", "-e", code, str(PAGE)],
        input=json.dumps(texts),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(run.stdout)


def test_the_page_shows_the_current_planner():
    saved = (PAGE / "data.js").read_text(encoding="utf-8")
    assert saved == data_js(), "run: python -m scripts.build_page"


def test_the_story_ends_its_parts_on_suspense():
    p = plan(STORY)
    s = p["sentences"]
    ends = [s[last]["score"] for _, last in p["autoreel"][:-1]]
    clock = [s[last]["score"] for _, last in p["clock"][:-1]]
    assert min(ends) > max(clock)
    for first, last in p["autoreel"]:
        assert 90 <= s[last]["end"] - s[first]["start"] <= 180


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_javascript_and_python_cut_at_the_same_places():
    texts = [STORY, "One line only.", "मैंने आवाज़ सुनी। वहाँ कौन था?"]
    texts += [mixed_story(seed) for seed in range(120)]
    for text, js in zip(texts, in_javascript(texts), strict=True):
        py = plan(text)
        assert [x["text"] for x in js["sentences"]] == [x["text"] for x in py["sentences"]]
        assert [x["why"] for x in js["sentences"]] == [x["why"] for x in py["sentences"]]
        assert [x["score"] for x in js["sentences"]] == pytest.approx(
            [x["score"] for x in py["sentences"]], abs=0.0011
        )
        assert js["autoreel"] == [list(p) for p in py["autoreel"]], text[:80]
        assert js["clock"] == [list(p) for p in py["clock"]]
