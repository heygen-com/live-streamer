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

    async def fake_author(client, *, bundle, memory="", chat_messages=None, submitter=None):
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

    async def fake_author(client, *, bundle, memory="", chat_messages=None, submitter=None):
        called["author"] += 1
        raise AssertionError("author must not run for a non-repo page")

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode", fake_author)

    produced = await produce_episode(
        "https://github.com/trending", hidden_executor=object(), client=object(),
    )
    assert produced is None
    assert called["author"] == 0


# ─── Streaming variant ───────────────────────────────────────────────────

from showrunner.episode_author import CueIntent  # noqa: E402
from showrunner.episode_pipeline import produce_episode_stream  # noqa: E402


async def _collect_stream(gen):
    out = []
    async for item in gen:
        out.append(item)
    return out


@pytest.mark.asyncio
async def test_produce_episode_stream_grounds_each_scene_as_it_arrives(monkeypatch) -> None:
    """The streaming producer captures once, then yields each grounded
    SegmentPlan as the LLM emits its scene, then the final Verdict."""
    bundle = _bundle()
    s1 = Scene(beat="claim", narration="The pitch says agentic framework, sure.",
               cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),))
    s2 = Scene(beat="install", narration="Install is one line: just run pip install bar.",
               cue_intents=())
    v = Verdict(score=33, line="Needs receipts.")
    seg1 = SegmentPlan(title="claim", narration=s1.narration, cues=(), source="episode")
    seg2 = SegmentPlan(title="install", narration=s2.narration, cues=(), source="episode")

    grounded: list[tuple[str, str]] = []

    async def fake_capture(executor, url, **kw):
        return bundle

    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        # emit two scenes then a verdict
        yield s1
        yield s2
        yield v

    def fake_ground_scene(scene, b, *, current_page=None):
        grounded.append((scene.beat, scene.narration))
        return seg1 if scene.beat == "claim" else seg2

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode_stream", fake_author_stream)
    monkeypatch.setattr(episode_pipeline, "_ground_scene", fake_ground_scene)
    # silence the log helpers (they read SegmentCue.cue.target which is empty here)
    monkeypatch.setattr(episode_pipeline, "_log_density", lambda *a, **k: None)
    monkeypatch.setattr(episode_pipeline, "_log_backward_jumps", lambda *a, **k: None)

    events = await _collect_stream(produce_episode_stream(
        "https://github.com/foo/bar", hidden_executor=object(), client=object(), memory="m",
    ))
    # 2 SegmentPlans + 1 Verdict, in arrival order
    assert [type(e).__name__ for e in events] == ["SegmentPlan", "SegmentPlan", "Verdict"]
    assert events[0].title == "claim"
    assert events[1].title == "install"
    assert events[2].score == 33
    # Each scene was grounded once.
    assert [g[0] for g in grounded] == ["claim", "install"]


@pytest.mark.asyncio
async def test_produce_episode_stream_skips_non_repo_without_authoring(monkeypatch) -> None:
    """Same Landmine-#5 guard as the one-shot path: non-repo yields nothing
    and never opens the author stream."""
    called = {"author_stream": 0}
    non_repo = EvidenceBundle(
        repo_url="https://github.com/trending",
        snapshot=PageSnapshot(url="https://github.com/trending", repo_map=None),
        readme_text="", outline=(),
    )

    async def fake_capture(executor, url, **kw):
        return non_repo

    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        called["author_stream"] += 1
        raise AssertionError("author_episode_stream must not run for a non-repo page")
        yield  # pragma: no cover

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode_stream", fake_author_stream)

    events = await _collect_stream(produce_episode_stream(
        "https://github.com/trending", hidden_executor=object(), client=object(),
    ))
    assert events == []
    assert called["author_stream"] == 0


@pytest.mark.asyncio
async def test_produce_episode_stream_skips_unusable_scenes(monkeypatch) -> None:
    """A scene the grounder rejects (returns None) is silently dropped; later
    scenes + the verdict still arrive."""
    bundle = _bundle()
    s1 = Scene(beat="bad", narration="x", cue_intents=())
    s2 = Scene(beat="good", narration="Real narration here that grounds cleanly.", cue_intents=())
    seg_good = SegmentPlan(title="good", narration=s2.narration, cues=(), source="episode")

    async def fake_capture(executor, url, **kw):
        return bundle

    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        yield s1
        yield s2
        yield Verdict(score=10, line="x")

    def fake_ground_scene(scene, b, *, current_page=None):
        return None if scene.beat == "bad" else seg_good

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode_stream", fake_author_stream)
    monkeypatch.setattr(episode_pipeline, "_ground_scene", fake_ground_scene)
    monkeypatch.setattr(episode_pipeline, "_log_density", lambda *a, **k: None)
    monkeypatch.setattr(episode_pipeline, "_log_backward_jumps", lambda *a, **k: None)

    events = await _collect_stream(produce_episode_stream(
        "https://github.com/foo/bar", hidden_executor=object(), client=object(),
    ))
    # bad scene dropped (no yield), good scene emitted, then verdict
    assert [type(e).__name__ for e in events] == ["SegmentPlan", "Verdict"]
    assert events[0].title == "good"
    assert events[1].score == 10
