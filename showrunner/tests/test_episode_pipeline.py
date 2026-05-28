import pytest

from showrunner import episode_pipeline
from showrunner.browser_director import PageSnapshot, RepoMap
from showrunner.episode_author import EpisodePlan, Scene, Verdict
from showrunner.episode_capture import EvidenceBundle
from showrunner.episode_pipeline import ProducedEpisode, produce_episode
from showrunner.segment_plan import SegmentPlan


def _bundle() -> EvidenceBundle:
    snap = PageSnapshot(url="https://github.com/foo/bar", repo_map=RepoMap(owner="foo", name="bar"))
    return EvidenceBundle(repo_url="https://github.com/foo/bar", snapshot=snap, readme_text="agentic framework", outline=())


@pytest.mark.asyncio
async def test_produce_episode_chains_capture_author_ground(monkeypatch) -> None:
    captured = {"capture": 0, "author": 0, "ground": 0}
    bundle = _bundle()
    plan = EpisodePlan(
        scenes=(Scene(beat="claim", narration="The pitch says agentic framework.",
                      cue_intents=()),),
        verdict=Verdict(score=33, line="Needs receipts."),
    )
    segs = [SegmentPlan(title="claim", narration="The pitch says agentic framework.", cues=(), source="episode")]

    async def fake_capture(executor, url, **kw):
        captured["capture"] += 1
        assert url == "https://github.com/foo/bar"
        return bundle

    async def fake_author(client, *, bundle, memory=""):
        captured["author"] += 1
        return plan

    def fake_ground(p, b):
        captured["ground"] += 1
        return segs

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode", fake_author)
    monkeypatch.setattr(episode_pipeline, "ground_episode", fake_ground)

    produced = await produce_episode(
        "https://github.com/foo/bar", hidden_executor=object(), client=object(), memory="m",
    )

    assert isinstance(produced, ProducedEpisode)
    assert produced.segments == segs
    assert produced.verdict.score == 33
    assert produced.repo_url == "https://github.com/foo/bar"
    # exactly one of each (one LLM call: author)
    assert captured == {"capture": 1, "author": 1, "ground": 1}


@pytest.mark.asyncio
async def test_produce_episode_skips_non_repo_without_authoring(monkeypatch) -> None:
    """Landmine #5: a non-repo page (no repo_map) returns None and never calls
    the author — no wasted LLM call. The loop falls back to reactive."""
    called = {"author": 0}
    non_repo = EvidenceBundle(
        repo_url="https://github.com/trending",
        snapshot=PageSnapshot(url="https://github.com/trending", repo_map=None),
        readme_text="", outline=(),
    )

    async def fake_capture(executor, url, **kw):
        return non_repo

    async def fake_author(client, *, bundle, memory=""):
        called["author"] += 1
        raise AssertionError("author must not run for a non-repo page")

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode", fake_author)

    produced = await produce_episode(
        "https://github.com/trending", hidden_executor=object(), client=object(),
    )
    assert produced is None
    assert called["author"] == 0
