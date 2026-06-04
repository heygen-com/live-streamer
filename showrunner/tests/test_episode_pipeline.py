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
async def test_produce_episode_stream_applies_sequential_walk_gate(monkeypatch) -> None:
    """REGRESSION (2026-06-03): the forward-section-jump backstop must run on the
    LIVE streaming path. It was only wired into the batch ground_episode, so it
    never ran in production (caught because episode.section_walk_armed was absent
    from a live log). Verify produce_episode_stream invokes the gate per
    NON-verdict scene (the verdict beat is exempt)."""
    bundle = _bundle()
    s1 = Scene(beat="claim", narration="The pitch says agentic framework, sure.", cue_intents=())
    s2 = Scene(beat="install", narration="Install is one line: just run pip install bar.", cue_intents=())
    v = Verdict(score=33, line="Needs receipts.")
    seg1 = SegmentPlan(title="claim", narration=s1.narration, cues=(), source="episode")
    seg2 = SegmentPlan(title="install", narration=s2.narration, cues=(), source="episode")

    async def fake_capture(executor, url, **kw):
        return bundle

    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        yield s1
        yield s2
        yield v

    def fake_ground_scene(scene, b, *, current_page=None):
        return seg1 if scene.beat == "claim" else seg2

    gate_calls: list[str] = []
    real_gate = episode_pipeline._filter_forward_section_jumps

    def spy_gate(plan, b, ranks, *, max_rank):
        gate_calls.append(plan.title)
        return real_gate(plan, b, ranks, max_rank=max_rank)

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode_stream", fake_author_stream)
    monkeypatch.setattr(episode_pipeline, "_ground_scene", fake_ground_scene)
    monkeypatch.setattr(episode_pipeline, "_filter_forward_section_jumps", spy_gate)
    monkeypatch.setattr(episode_pipeline, "_log_density", lambda *a, **k: None)
    monkeypatch.setattr(episode_pipeline, "_log_backward_jumps", lambda *a, **k: None)

    await _collect_stream(produce_episode_stream(
        "https://github.com/foo/bar", hidden_executor=object(), client=object(), memory="m",
    ))
    assert gate_calls == ["claim", "install"]   # ran per non-verdict scene, not the verdict


@pytest.mark.asyncio
async def test_produce_episode_stream_defers_code_scenes_to_the_finale(monkeypatch) -> None:
    """Code is the FINALE (2026-06-03): a code/file-blob scene emitted MID-stream
    is deferred and flushed right before the verdict, so the full README walk
    comes first, THEN the code dive, THEN the verdict — even though the author
    streamed the code dive before the later README scene."""
    bundle = _bundle()
    claim = Scene(beat="claim", narration="The pitch says agentic framework.", cue_intents=())
    code = Scene(beat="code_dive", narration="Open the source — one giant god function.", cue_intents=())
    features = Scene(beat="features", narration="Down to the features list, then.", cue_intents=())
    vbeat = Scene(beat="verdict", narration="Final read on this one. 40 out of 100.", cue_intents=())
    v = Verdict(score=40, line="x")

    async def fake_capture(executor, url, **kw):
        return bundle

    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        yield claim
        yield code       # emitted 2nd, but it's a code dive → must be deferred
        yield features   # README scene emitted AFTER the code dive
        yield vbeat
        yield v

    def fake_ground_scene(scene, b, *, current_page=None):
        return SegmentPlan(title=scene.beat, narration=scene.narration, cues=(), source="episode")

    def fake_target_url(scene, b):
        # classify ONLY the code_dive as a captured source-file scene
        if scene.beat == "code_dive":
            return ("https://github.com/foo/bar/blob/main/x.py", "def f(): ...")
        return (None, None)

    monkeypatch.setattr(episode_pipeline, "capture_repo", fake_capture)
    monkeypatch.setattr(episode_pipeline, "author_episode_stream", fake_author_stream)
    monkeypatch.setattr(episode_pipeline, "_ground_scene", fake_ground_scene)
    monkeypatch.setattr(episode_pipeline, "_scene_target_url", fake_target_url)
    monkeypatch.setattr(episode_pipeline, "_log_density", lambda *a, **k: None)
    monkeypatch.setattr(episode_pipeline, "_log_backward_jumps", lambda *a, **k: None)

    events = await _collect_stream(produce_episode_stream(
        "https://github.com/foo/bar", hidden_executor=object(), client=object(), memory="m",
    ))
    titles = [e.title if hasattr(e, "title") else type(e).__name__ for e in events]
    # README first (claim, features), THEN the "open the code" bridge, THEN the
    # deferred code dive, THEN verdict (2026-06-03: the bridge speaks the move
    # into the file + scrolls to the file tree so it isn't an abrupt teleport).
    assert titles == ["claim", "features", "code_bridge", "code_dive", "verdict", "Verdict"]
    # The bridge sits immediately before the first code scene and carries the
    # visible scroll-to-file-tree cue.
    bridge = next(e for e in events if getattr(e, "title", "") == "code_bridge")
    assert bridge.source == "code_bridge"
    # Bridge centers the file tree (scroll_to_anchor, block:center) — no y=0
    # overshoot; carries a file-tree selector in cue.value.
    bcue = next(c.cue for c in bridge.cues if c.cue.op == "scroll_to_anchor")
    assert "folders-and-files" in (bcue.value or "")
    # ...and lands the cursor ON the file's tree row (verified live DOM selector).
    pcue = next(c.cue for c in bridge.cues if c.cue.op == "point")
    assert "react-directory-row-name-cell-large-screen" in (pcue.target or "")
    assert pcue.target.endswith('/blob/main/x.py"]')   # top-level file → its own row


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


def test_file_tree_row_selector_toplevel_vs_nested() -> None:
    from showrunner.episode_pipeline import _file_tree_row_selector
    # top-level file → its own /blob/ row
    s = _file_tree_row_selector("https://github.com/o/r/blob/main/CONTRIBUTING.md")
    assert s.endswith('/blob/main/CONTRIBUTING.md"]')
    assert "react-directory-row-name-cell-large-screen" in s
    # nested file → the top-level ANCESTOR FOLDER's /tree/ row
    s2 = _file_tree_row_selector("https://github.com/o/r/blob/main/skills/ai4trade/SKILL.md")
    assert s2.endswith('/tree/main/skills"]')
    # ?plain=1#L anchors don't confuse it
    s3 = _file_tree_row_selector("https://github.com/o/r/blob/master/ROADMAP.md?plain=1#L21")
    assert s3.endswith('/blob/master/ROADMAP.md"]')
    assert _file_tree_row_selector(None) is None
    assert _file_tree_row_selector("https://example.com/no-blob") is None
