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
    entry, browse_scene, pick_scene, returned_map = result
    assert entry.repo_slug == "a/one"
    assert browse_scene.beat == "browse"
    assert pick_scene.beat == "pick"
    # The captured trending_map is threaded back so the caller can ground
    # the scenes' cue_intents against entry selectors.
    assert returned_map is not None
    assert returned_map.entries[0].repo_slug == "a/one"


def test_humanize_prior_repo_display_titles() -> None:
    """Minor (2026-05-31): the bridge/callback repo name should be display-cased
    — 'stable worldmodel' read awkwardly lowercase."""
    from showrunner.episode_transitions import _humanize_prior_repo
    assert _humanize_prior_repo("galilai-group/stable-worldmodel") == "Stable Worldmodel"
    assert _humanize_prior_repo("codecrafters-io/build-your-own-x") == "Build Your Own X"
    assert _humanize_prior_repo("anthropics/skills") == "Skills"
    assert _humanize_prior_repo("") == "the last one"


def test_force_prior_bridge_overwrites_wrong_verdict() -> None:
    """Fix 1 (2026-05-31): the deterministic bridge replaces the LLM's opening
    with the ACTUAL prior verdict, dropping any stale verdict it spoke."""
    from showrunner.episode_transitions import force_prior_bridge
    from showrunner.show_ledger import EpisodeSummary

    prior = EpisodeSummary(repo="galilai-group/stable-worldmodel", score=62,
                           verdict_line="real bones")
    # LLM wrongly led with a stale verdict pulled from memory.
    narration = "Cursor plugins gets a 38. Anyway, trending today is loud. Let's open skills."
    out = force_prior_bridge(narration, prior)
    assert "stable worldmodel" in out.lower()  # correct prior repo named
    assert "62" in out                          # correct prior score
    assert "gets a 38" not in out               # stale verdict dropped
    assert "trending today is loud" in out      # body preserved
    # No-op without a prior verdict (first episode of the run).
    assert force_prior_bridge(narration, None) == narration


@pytest.mark.asyncio
async def test_produce_trending_pick_overwrites_bridge_from_prior_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: produce_trending_pick rewrites the browse opening from
    ctx.prior_summary even when the authored browse scene named a wrong verdict."""
    from showrunner.show_ledger import EpisodeSummary
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        return (
            Scene(beat="browse", narration="Cursor plugins gets a 38. Trending is loud today.", cue_intents=()),
            Scene(beat="pick", narration="a/one — graph DB.",
                  cue_intents=(CueIntent(kind="item", text="a/one", anchor="graph DB"),)),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)
    prior = EpisodeSummary(repo="galilai-group/stable-worldmodel", score=62, verdict_line="x")
    result = await produce_trending_pick(
        executor=MagicMock(), client=MagicMock(), memory="", trending_map=tm, prior_summary=prior,
    )
    assert result is not None
    _, browse_scene, _, _ = result
    assert "62" in browse_scene.narration
    assert "stable worldmodel" in browse_scene.narration.lower()
    assert "gets a 38" not in browse_scene.narration
    assert "Trending is loud today" in browse_scene.narration  # body kept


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
    entry, _browse, _pick, _map = result
    assert entry.repo_slug == "a/one"  # rank-1 deterministic fallback


@pytest.mark.asyncio
async def test_produce_trending_pick_uses_supplied_filtered_map_without_recapture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the caller passes an already-filtered trending_map, the pick
    must come from THAT map and capture_trending must NOT be called
    (otherwise raw /trending re-introduces already-roasted repos —
    the 2026-05-30 duplicate-rank-1 bug)."""
    filtered = TrendingMap(entries=(_entry(3, "fresh/repo"), _entry(5, "also/fresh")), period="weekly")

    capture_calls = {"n": 0}

    async def boom_capture(executor, period="today"):  # pragma: no cover - must not run
        capture_calls["n"] += 1
        raise AssertionError("capture_trending must not be called when a map is supplied")

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        # The author must see the SUPPLIED map (weekly, filtered).
        assert ctx.trending_map is filtered
        return (
            Scene(beat="browse", narration="Quiet chat — weekly board it is.", cue_intents=()),
            Scene(
                beat="pick", narration="fresh/repo — never roasted. In we go.",
                cue_intents=(CueIntent(kind="item", text="fresh/repo", anchor="in we go"),),
            ),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", boom_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)

    result = await produce_trending_pick(
        executor=MagicMock(), client=MagicMock(), memory="", trending_map=filtered
    )
    assert result is not None
    entry, _browse, _pick, returned_map = result
    assert capture_calls["n"] == 0
    assert entry.repo_slug == "fresh/repo"
    assert returned_map is filtered


# ─── 2026-05-28 operator cap: non-verdict scenes ≤ 135s cumulative ─────


def _long_narration(seconds: float) -> str:
    """Build narration of approximately `seconds` of estimated speech.
    Uses DEFAULT_WORDS_PER_SECOND = 2.5 → words = seconds * 2.5."""
    from showrunner.segment_plan import DEFAULT_WORDS_PER_SECOND
    n_words = max(2, int(seconds * DEFAULT_WORDS_PER_SECOND))
    return " ".join(["word"] * n_words) + "."


@pytest.mark.asyncio
async def test_produce_episode_stream_caps_at_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator hard ceiling: non-verdict scenes total ≤135s. Any scene
    that would push past the cap is dropped before reaching the deque.
    The Verdict object and verdict-beat scene always pass through."""
    from showrunner.episode_pipeline import produce_episode_stream, EPISODE_MAX_ROAST_DURATION_SEC
    from showrunner.episode_author import Scene as _AScene, Verdict as _AVerdict
    from showrunner.episode_capture import EvidenceBundle, OutlineEntry
    from showrunner.browser_director import PageSnapshot, RepoAnchor, RepoMap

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

    async def fake_capture(executor, url, **kw):
        return bundle

    # 7 non-verdict scenes × 30s ≈ 210s > 135s cap → some must drop.
    # The verdict-beat scene + Verdict object always pass through.
    async def fake_author_stream(client, *, bundle, memory="", chat_messages=None, submitter=None):
        for i in range(7):
            yield _AScene(beat=f"scene{i}", narration=_long_narration(30.0), cue_intents=())
        yield _AScene(beat="verdict", narration=_long_narration(10.0), cue_intents=())
        yield _AVerdict(score=42, line="42 out of 100.")

    def fake_ground_scene(item, bundle, *, current_page=None):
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

    from showrunner.segment_plan import SegmentPlan
    from showrunner.episode_author import Verdict
    scenes = [x for x in yielded if isinstance(x, SegmentPlan)]
    verdicts = [x for x in yielded if isinstance(x, Verdict)]
    non_verdict = [s for s in scenes if (s.title or "").lower() != "verdict"]
    non_verdict_sec = sum(s.estimated_speech_sec for s in non_verdict)
    assert non_verdict_sec <= EPISODE_MAX_ROAST_DURATION_SEC
    # Some non-verdict scenes were dropped (7 × 30s > 135s).
    assert len(non_verdict) < 7
    # Verdict-beat scene passes through alongside the Verdict object.
    assert any((s.title or "").lower() == "verdict" for s in scenes)
    assert len(verdicts) == 1


@pytest.mark.asyncio
async def test_produce_episode_one_shot_caps_at_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same hard ceiling on the one-shot path: non-verdict scene duration
    is capped, verdict scene is always preserved at the tail."""
    from showrunner.episode_pipeline import produce_episode, EPISODE_MAX_ROAST_DURATION_SEC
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

    async def fake_capture(executor, url, **kw):
        return bundle

    # 8 non-verdict scenes × 30s = 240s > 135s; producer must trim.
    async def fake_author(client, *, bundle, memory="", chat_messages=None, submitter=None):
        scenes = tuple(
            _AScene(beat=f"s{i}", narration=_long_narration(30.0), cue_intents=())
            for i in range(8)
        ) + (_AScene(beat="verdict", narration=_long_narration(10.0), cue_intents=()),)
        return EpisodePlan(scenes=scenes, verdict=_AVerdict(score=30, line="30 out of 100."))

    def fake_ground_episode(plan, bundle):
        return [
            SegmentPlan(title=s.beat, narration=s.narration, cues=(), source="episode")
            for s in plan.scenes
        ]

    monkeypatch.setattr("showrunner.episode_pipeline.capture_repo", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_episode", fake_author)
    monkeypatch.setattr("showrunner.episode_pipeline.ground_episode", fake_ground_episode)

    produced = await produce_episode(url="https://github.com/o/r", hidden_executor=MagicMock(), client=MagicMock())
    assert produced is not None
    non_verdict = [s for s in produced.segments if (s.title or "").lower() != "verdict"]
    non_verdict_sec = sum(s.estimated_speech_sec for s in non_verdict)
    assert non_verdict_sec <= EPISODE_MAX_ROAST_DURATION_SEC
    # The verdict-beat scene is always preserved at the tail.
    assert produced.segments[-1].title.lower() == "verdict"
    # And some non-verdict scenes were trimmed.
    assert len(non_verdict) < 8
