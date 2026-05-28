"""Plan §7+§8 Task 9: produce_trending_pick — wraps capture_trending +
author_transition(TRENDING_BROWSE) and returns
(chosen_entry, browse_scene, pick_scene). ONE LLM call produces both
scenes (per the TRENDING_BROWSE prompt's `scenes=2` contract); 2026-05-28
this was de-duplicated after the compile site was making a second
identical author_transition call, producing duplicate "pick" segments
in the deque.
"""

from unittest.mock import MagicMock

import pytest

from showrunner.episode_pipeline import produce_trending_pick
from showrunner.trending_map import TrendingEntry, TrendingMap


def _entry(rank: int, slug: str) -> TrendingEntry:
    return TrendingEntry(
        repo_slug=slug, repo_url=f"https://github.com/{slug}",
        headline_text=slug, description="x",
        selector=f'css=a[href$="/{slug}"]', rank=rank, language="Python",
    )


@pytest.mark.asyncio
async def test_produce_trending_pick_returns_entry_and_pick_scene(monkeypatch: pytest.MonkeyPatch) -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")

    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=tm)

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        return (
            Scene(beat="browse", narration="Chat is quiet. Let's see what's hot.", cue_intents=()),
            Scene(
                beat="pick", narration="a/one — graph DB. Worth a look.",
                cue_intents=(CueIntent(kind="item", text="a/one", anchor="worth a look"),),
            ),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is not None
    entry, browse_scene, pick_scene = result
    assert entry.repo_slug == "a/one"
    assert browse_scene.beat == "browse"
    assert pick_scene.beat == "pick"


@pytest.mark.asyncio
async def test_produce_trending_pick_returns_none_on_empty_map(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        empty = TrendingMap(entries=(), period="today")
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=empty,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=empty)

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is None


@pytest.mark.asyncio
async def test_produce_trending_pick_falls_back_to_rank1_on_invalid_pick(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the author's pick-scene names a slug not in the map, we pick rank 1."""
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")

    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=tm)

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        return (
            Scene(beat="browse", narration="Let's see.", cue_intents=()),
            Scene(
                beat="pick", narration="zzz/notreal — looks fun.",
                cue_intents=(CueIntent(kind="item", text="zzz/notreal", anchor="looks fun"),),
            ),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is not None
    entry, _browse, _pick = result
    assert entry.repo_slug == "a/one"  # rank-1 deterministic fallback


# ─── 2026-05-28 operator cap: episodes ≤ 2 minutes (5 roast scenes) ────


@pytest.mark.asyncio
async def test_produce_episode_stream_caps_at_five_scenes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator hard ceiling: episodes must run ≤120s of audio. With each
    scene 16-26s, 5 scenes × ~22s ≈ 110s — the cap. Any scenes the LLM
    streams beyond 5 are dropped before reaching the deque. The Verdict
    object still gets through."""
    from showrunner.episode_pipeline import produce_episode_stream, EPISODE_MAX_ROAST_SCENES
    from showrunner.episode_author import Scene as _AScene, Verdict as _AVerdict
    from showrunner.episode_capture import EvidenceBundle, OutlineEntry
    from showrunner.browser_director import PageSnapshot, RepoAnchor, RepoMap

    # Build a repo bundle so produce_episode_stream doesn't bail on non-repo.
    snapshot = PageSnapshot(
        url="https://github.com/o/r", title="o / r", visible_text="", viewport_text="",
        viewport_elements=(), scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=RepoMap(
            owner="o", name="r",
            anchors=(RepoAnchor(id="readme-root", kind="readme_root", label="README", selector="css=#readme-root"),),
            file_tree=(), about=None, homepage_url=None, package_files=(),
            has_docs_folder=False, has_examples_folder=False, activity=None,
        ),
        trending_map=None,
    )
    bundle = EvidenceBundle(repo_url="https://github.com/o/r", snapshot=snapshot, readme_text="x", outline=())

    async def fake_capture(executor, url):
        return bundle

    async def fake_author_stream(client, *, bundle, memory=""):
        # Emit 7 scenes (over the cap) + a verdict at the end.
        for i in range(7):
            yield _AScene(beat=f"scene{i}", narration=f"Scene {i} narration here.", cue_intents=())
        yield _AVerdict(score=42, line="42 out of 100.")

    def fake_ground_scene(item, bundle):
        # Pretend grounding always succeeds.
        from showrunner.segment_plan import SegmentPlan
        return SegmentPlan(title=item.beat, narration=item.narration, cues=(), source="episode")

    monkeypatch.setattr("showrunner.episode_pipeline.capture_repo", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_episode_stream", fake_author_stream)
    monkeypatch.setattr("showrunner.episode_pipeline._ground_scene", fake_ground_scene)
    monkeypatch.setattr("showrunner.episode_pipeline._log_density", lambda *a, **kw: None)
    monkeypatch.setattr("showrunner.episode_pipeline._log_backward_jumps", lambda *a, **kw: None)

    yielded = []
    async for item in produce_episode_stream(url="https://github.com/o/r", hidden_executor=MagicMock(), client=MagicMock()):
        yielded.append(item)

    # Count scenes (SegmentPlan) and verdicts.
    from showrunner.segment_plan import SegmentPlan
    from showrunner.episode_author import Verdict
    scenes = [x for x in yielded if isinstance(x, SegmentPlan)]
    verdicts = [x for x in yielded if isinstance(x, Verdict)]
    assert len(scenes) == EPISODE_MAX_ROAST_SCENES  # capped at 5
    assert len(verdicts) == 1  # verdict still passed through


@pytest.mark.asyncio
async def test_produce_episode_one_shot_caps_at_five_scenes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same hard ceiling on the one-shot path."""
    from showrunner.episode_pipeline import produce_episode, EPISODE_MAX_ROAST_SCENES
    from showrunner.episode_author import EpisodePlan, Scene as _AScene, Verdict as _AVerdict
    from showrunner.episode_capture import EvidenceBundle
    from showrunner.browser_director import PageSnapshot, RepoAnchor, RepoMap
    from showrunner.segment_plan import SegmentPlan

    snapshot = PageSnapshot(
        url="https://github.com/o/r", title="o / r", visible_text="", viewport_text="",
        viewport_elements=(), scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=RepoMap(
            owner="o", name="r",
            anchors=(RepoAnchor(id="readme-root", kind="readme_root", label="README", selector="css=#readme-root"),),
            file_tree=(), about=None, homepage_url=None, package_files=(),
            has_docs_folder=False, has_examples_folder=False, activity=None,
        ),
        trending_map=None,
    )
    bundle = EvidenceBundle(repo_url="https://github.com/o/r", snapshot=snapshot, readme_text="x", outline=())

    async def fake_capture(executor, url):
        return bundle

    async def fake_author(client, *, bundle, memory=""):
        scenes = tuple(_AScene(beat=f"s{i}", narration=f"narr {i}", cue_intents=()) for i in range(8))
        return EpisodePlan(scenes=scenes, verdict=_AVerdict(score=30, line="30 out of 100."))

    def fake_ground_episode(plan, bundle):
        return [SegmentPlan(title=s.beat, narration=s.narration, cues=(), source="episode") for s in plan.scenes]

    monkeypatch.setattr("showrunner.episode_pipeline.capture_repo", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_episode", fake_author)
    monkeypatch.setattr("showrunner.episode_pipeline.ground_episode", fake_ground_episode)

    produced = await produce_episode(url="https://github.com/o/r", hidden_executor=MagicMock(), client=MagicMock())
    assert produced is not None
    assert len(produced.segments) == EPISODE_MAX_ROAST_SCENES  # capped from 8 to 5
