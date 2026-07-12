# Episode v2 — Plan 4: Runtime Wiring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty.

**Goal:** Wire the engine (capture → author → ground) into the autonomous loop **behind an `episode_mode` flag**, feeding grounded `SegmentPlan`s through the EXISTING `_planned_slot`/pusher one scene at a time. Compile one episode per repo (one LLM call), pop its scenes individually, and **fall back to the reactive planner** on author/ground failure, empty output, or URL divergence. Reactive mode (`episode_mode=False`) is byte-for-byte unchanged.

**Architecture:** The loop's `_plan_one_scene` gains a short episode branch at the top: in episode mode, serve the next pre-grounded scene from an in-memory `deque`; when the deque is empty, compile the next episode via an injected `episode_producer` (capture+author+ground), refill the deque, and pop the first scene. Empty/failed production or a live-URL mismatch returns `None`, so `_plan_one_scene` falls through to the existing reactive path. A new `episode_pipeline.produce_episode` chains the three already-built/already-tested pieces. `CommitQueue.discard` is added for the divergence path (Landmine #6).

**Tech Stack:** Python 3.12, `pytest` + `pytest-asyncio`. Tests run from `showrunner/`.

**Depends on:** Plan 1 (`capture_repo`/`EvidenceBundle`), Plan 2 (`author_episode`/`EpisodePlan`/`Verdict`), Plan 3 (`ground_episode`). The reactive path, runtime, pusher, pipeline, and `STABLE_SYSTEM_PROMPT` are unchanged. Baseline must be fully green (Plan 3 Task 2 cleared the 3 director failures).

**v1 scope boundary (honest):** Plan 4 compiles ONE episode from a single configured seed URL, plays its scenes, then falls back to reactive. **Repo selection/rotation (chat-queue-first + scout filler) is Plan 5**; this plan proves the queue→slot→pusher flow + fallback + the divergence guard. The verdict from production is stashed (`_episode_verdict`) for Plan 7 but not yet surfaced.

---

## File Structure

- **Modify** `showrunner/showrunner/commit_queue.py` — add `discard(segment_id) -> int` (Landmine #6).
- **Create** `showrunner/showrunner/episode_pipeline.py` — `ProducedEpisode` + `produce_episode(url, *, hidden_executor, client, memory)` chaining capture→author→ground.
- **Modify** `showrunner/showrunner/autonomous_loop.py` — `AutonomousLoopConfig.episode_mode`/`episode_seed_url`; constructor `episode_producer` param + episode state; `_plan_one_scene` episode branch; `_next_episode_scene` / `_compile_next_episode` / `_next_episode_url` / `_wrap_episode_scene` + URL guard.
- **Modify** `showrunner/tests/test_commit_queue.py` — discard test.
- **Create** `showrunner/tests/test_episode_pipeline.py` — pipeline test.
- **Create** `showrunner/tests/test_autonomous_loop_episode.py` — episode-wiring tests (loop built via `__new__` + attribute setup, like the executor unit tests).

---

## Task 1: `CommitQueue.discard(segment_id)`

**Files:**
- Modify: `showrunner/showrunner/commit_queue.py`
- Test: `showrunner/tests/test_commit_queue.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_commit_queue.py`:

```python
from showrunner.commit_queue import CommitQueue
from showrunner.segment_plan import SegmentPlan, compile_segment


def _committed(queue: CommitQueue, segment_id: str, narration: str) -> str:
    compiled = compile_segment(SegmentPlan(title="t", narration=narration, cues=()))
    planned = queue.plan(compiled, segment_id=segment_id)
    queue.commit(planned)
    return segment_id


def test_discard_removes_committed_segment_and_updates_total() -> None:
    queue = CommitQueue()
    _committed(queue, "a", "First scene narration that is long enough to count.")
    _committed(queue, "b", "Second scene narration that is also sufficiently long.")
    before = queue.committed_speech_sec
    assert queue.size == 2

    removed = queue.discard("a")

    assert removed == 1
    assert queue.size == 1
    assert queue.peek_next_for_speech().segment_id == "b"
    assert queue.committed_speech_sec < before


def test_discard_missing_segment_is_noop() -> None:
    queue = CommitQueue()
    _committed(queue, "a", "Only scene narration that is long enough to count here.")
    assert queue.discard("does-not-exist") == 0
    assert queue.size == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_commit_queue.py -q -k discard`
Expected: FAIL — `discard` not defined.

- [ ] **Step 3: Implement**

Add to `CommitQueue` in `showrunner/showrunner/commit_queue.py` (after `pop_for_speech`):

```python
    def discard(self, segment_id: str) -> int:
        """Remove committed segment(s) by id without speaking them.

        Used when a queued scene is invalidated before it can be pushed
        (e.g., the live page diverged from what the scene was authored
        against). Returns the number of segments removed. Logs each as
        ABANDONED so the trace shows the scene was dropped, not spoken.
        """
        kept: list[PlannedSegment] = []
        removed = 0
        for item in self._items:
            if item.segment_id == segment_id:
                removed += 1
                self._append(
                    StreamEvent(
                        type=EventType.SEGMENT_ABANDONED,
                        segment_id=item.segment_id,
                        payload={"reason": "discarded_before_push"},
                    )
                )
            else:
                kept.append(item)
        self._items = kept
        return removed
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_commit_queue.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 2: `episode_pipeline.produce_episode`

**Files:**
- Create: `showrunner/showrunner/episode_pipeline.py`
- Test: `showrunner/tests/test_episode_pipeline.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_episode_pipeline.py`:

```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_pipeline.py -q`
Expected: FAIL — module not defined.

- [ ] **Step 3: Implement**

Create `showrunner/showrunner/episode_pipeline.py`:

```python
"""Glue: a repo URL -> grounded SegmentPlans, via the Episode v2 engine.

capture (1 navigation) -> author (1 LLM call) -> ground (0 calls). The loop
injects this as its `episode_producer`; it is the only place the three
engine modules are chained.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .episode_author import Verdict, author_episode
from .episode_capture import capture_repo
from .episode_grounder import ground_episode
from .segment_plan import SegmentPlan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProducedEpisode:
    segments: list[SegmentPlan]
    verdict: Verdict
    repo_url: str


async def produce_episode(
    url: str,
    *,
    hidden_executor,
    client,
    memory: str = "",
) -> ProducedEpisode | None:
    """One repo URL -> a fully grounded episode. ~1 LLM call.

    Returns None for a non-repo page (Landmine #5) so the caller falls back
    to reactive WITHOUT burning an author call. Raises whatever
    capture/author/ground raise; the caller (`_compile_next_episode`)
    catches and falls back to reactive.
    """
    bundle = await capture_repo(hidden_executor, url)
    if not bundle.is_repo:
        # Landmine #5: github.com/trending (and other non-repo pages) have no
        # README/anchors — authoring them wastes an LLM call and yields no
        # groundable cues. Skip before the author call; None -> reactive.
        logger.info("episode.skip_non_repo url=%s", url)
        return None
    plan = await author_episode(client, bundle=bundle, memory=memory)
    segments = ground_episode(plan, bundle)
    logger.info(
        "episode.produced url=%s scenes=%s verdict=%s",
        url, len(segments), plan.verdict.score,
    )
    return ProducedEpisode(segments=segments, verdict=plan.verdict, repo_url=url)
```

> **Audit note (Plan 1 executed):** the loop's `_compile_next_episode` already handles a `None`/empty producer result via `getattr(produced, "segments", []) or []` → empty scenes → reactive fallback. The `is_repo` guard here is the cheap, single place to honor Landmine #5; do not add a second guard in the loop.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_pipeline.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 3: Config flag + constructor plumbing + episode state

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (config ~97-124, constructor ~202-280)
- Test: `showrunner/tests/test_autonomous_loop_episode.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_autonomous_loop_episode.py`:

```python
from collections import deque

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig


def test_episode_config_defaults_off() -> None:
    cfg = AutonomousLoopConfig()
    assert cfg.episode_mode is False
    assert cfg.episode_seed_url == ""


def test_loop_exposes_episode_state_attrs() -> None:
    # The episode-mode attributes exist on a freshly built instance. We use
    # __new__ + minimal attribute setup (no real browser/LLM) to unit-test
    # the episode wiring in isolation.
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url="https://github.com/foo/bar")
    loop._episode_producer = None
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    assert loop._config.episode_mode is True
    assert loop._episode_producer is None
    assert list(loop._episode_scenes) == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: FAIL — `episode_mode`/`episode_seed_url` not on the config.

- [ ] **Step 3: Implement**

In `AutonomousLoopConfig` (after `locked_hosts`, ~line 124), add:

```python
    locked_hosts: frozenset[str] = frozenset()
    # Episode v2: when True, the planner serves pre-grounded episode scenes
    # (capture -> 1 author call -> deterministic grounding) from a queue,
    # falling back to the reactive planner on failure/empty/divergence.
    # OFF preserves the reactive path exactly.
    episode_mode: bool = False
    # v1 seed: the single repo the episode engine roasts before chat/scout
    # seeding lands (Plan 5). Empty disables episode production.
    episode_seed_url: str = ""
```

In `__init__`, add an `episode_producer` parameter (after `chat_queue`):

```python
        chat_queue: "ChatRequestQueue | None" = None,
        # Episode v2: an async callable `url -> ProducedEpisode` (capture +
        # author + ground). None disables episode production even if
        # config.episode_mode is True (the loop then runs reactive).
        episode_producer=None,
    ):
```

And in the constructor body (near the other state init, after `self._chat_queue = chat_queue`):

```python
        self._chat_queue = chat_queue
        self._episode_producer = episode_producer
        # Episode v2 state: pre-grounded scenes for the current episode,
        # popped one at a time into the planned slot.
        self._episode_scenes: deque[SegmentPlan] = deque()
        self._episode_repo_url: str = ""
        self._episode_seeded: bool = False
        self._episode_verdict = None  # ProducedEpisode.verdict; surfaced in Plan 7
```

(Ensure `SegmentPlan` is imported in `autonomous_loop.py` — it already is, used by `_build_chat_ack_scene`. `deque` is already imported.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: PASS. Then `cd showrunner && uv run pytest -q` — full suite stays green (pure additive plumbing; reactive defaults unchanged).

- [ ] **Step 5: Report.**

---

## Task 4: Episode scene source + `_plan_one_scene` branch + URL guard

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_plan_one_scene` ~943; add new methods)
- Test: `showrunner/tests/test_autonomous_loop_episode.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
import pytest

from showrunner.episode_pipeline import ProducedEpisode
from showrunner.episode_author import Verdict
from showrunner.segment_plan import SegmentPlan


def _episode_loop(producer, *, seed="https://github.com/foo/bar"):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._episode_producer = producer
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: seed  # live URL matches the episode repo
    return loop


def _seg(title: str) -> SegmentPlan:
    return SegmentPlan(title=title, narration=f"{title} narration long enough to count here.", cues=(), source="episode")


@pytest.mark.asyncio
async def test_next_episode_scene_serves_scenes_in_order_one_producer_call() -> None:
    calls = {"n": 0}

    async def producer(url):
        calls["n"] += 1
        return ProducedEpisode(segments=[_seg("claim"), _seg("install"), _seg("verdict")],
                               verdict=Verdict(score=30, line="x"), repo_url=url)

    loop = _episode_loop(producer)

    first = await loop._next_episode_scene()
    second = await loop._next_episode_scene()
    third = await loop._next_episode_scene()

    assert [r.plan.title for r in (first, second, third)] == ["claim", "install", "verdict"]
    assert all(r.request.source_label == "episode" for r in (first, second, third))
    assert calls["n"] == 1  # ONE episode compiled for three scenes
    assert loop._episode_verdict.score == 30


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_to_none_when_seed_exhausted() -> None:
    async def producer(url):
        return ProducedEpisode(segments=[_seg("only")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "only"   # episode scene
    # queue now empty; seed already used -> no url -> None -> reactive fallback
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_returns_empty() -> None:
    async def producer(url):
        return ProducedEpisode(segments=[], verdict=Verdict(score=0, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # empty grounding -> reactive


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_raises() -> None:
    async def producer(url):
        raise RuntimeError("capture failed")

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # exception -> reactive


@pytest.mark.asyncio
async def test_url_divergence_clears_queue_and_falls_back() -> None:
    async def producer(url):
        return ProducedEpisode(segments=[_seg("a"), _seg("b")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "a"  # compiles, serves "a"
    # the visible browser moved off the episode repo before "b"
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    assert await loop._next_episode_scene() is None              # diverged -> drop + fallback
    assert list(loop._episode_scenes) == []                      # queue cleared


@pytest.mark.asyncio
async def test_plan_one_scene_uses_episode_branch_when_available(monkeypatch) -> None:
    loop = _episode_loop(lambda url: None)
    sentinel = object()

    async def fake_next():
        return sentinel

    loop._next_episode_scene = fake_next
    result = await loop._plan_one_scene()
    assert result is sentinel  # episode scene served, reactive path not reached


@pytest.mark.asyncio
async def test_plan_one_scene_falls_through_to_reactive_when_no_episode(monkeypatch) -> None:
    loop = _episode_loop(lambda url: None)

    async def fake_next():
        return None  # no episode scene

    reached = {"reactive": False}

    async def fake_snapshot():
        reached["reactive"] = True
        from showrunner.browser_director import PageSnapshot
        return PageSnapshot(url="https://github.com/foo/bar")

    loop._next_episode_scene = fake_next
    # Minimal reactive-path stubs so _plan_one_scene can proceed past the branch.
    loop._pending_preflight_page = None
    loop._skip_next_scout_once = True   # skip scout to keep the test focused
    loop._latest_memory = None
    loop._executor = type("E", (), {"snapshot": staticmethod(fake_snapshot)})()

    class _Planner:
        async def plan_next_scene(self, ctx):
            return "REACTIVE_RESULT"

    loop._planner = _Planner()
    # vision off to avoid screenshot path
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url="x", vision_enabled=False, two_phase_planning=False)
    loop._show_state = None
    loop._recent_spoken_texts = deque()
    loop._recently_visited = deque()

    result = await loop._plan_one_scene()
    assert reached["reactive"] is True
    assert result == "REACTIVE_RESULT"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: FAIL — `_next_episode_scene` etc. not defined; `_plan_one_scene` has no episode branch.

- [ ] **Step 3: Implement**

Add the episode branch at the TOP of `_plan_one_scene` (before `used_pending_preflight = False`):

```python
    async def _plan_one_scene(self) -> ScenePlannerResult:
        # Episode v2: serve a pre-grounded episode scene if available.
        # On None (no episode / failure / divergence) fall through to the
        # reactive path below — which is the episode mode's safety net.
        if self._config.episode_mode and self._episode_producer is not None:
            episode_scene = await self._next_episode_scene()
            if episode_scene is not None:
                return episode_scene
        used_pending_preflight = False
        ...  # unchanged reactive body
```

Add the new methods (near `_maybe_dequeue_chat_request` / `_build_chat_ack_scene`):

```python
    def _next_episode_url(self) -> str:
        """The repo to compile the next episode from.

        Plan 4: the single configured seed, used ONCE. Plan 5 replaces this
        with chat-queue-first + scout filler. Returns "" when there is no
        next episode (the loop then runs reactive).
        """
        if not self._episode_seeded and self._config.episode_seed_url:
            return self._config.episode_seed_url
        return ""

    async def _compile_next_episode(self) -> None:
        """Produce one episode (capture + 1 author call + ground) and load its
        scenes into the queue. Never raises — failures leave the queue empty so
        the caller falls back to reactive."""
        url = self._next_episode_url()
        if not url:
            return
        self._episode_seeded = True  # consume the seed even on failure (no retry storm)
        try:
            produced = await self._episode_producer(url)
        except Exception as e:  # noqa: BLE001 - episode failure must not crash the loop
            logger.warning("autonomous_loop.episode_produce_failed url=%s error=%s", url, str(e)[:160])
            self._emit_debug("episode_produce_failed", {"url": url, "error": str(e)[:160]})
            return
        segments = list(getattr(produced, "segments", []) or [])
        if not segments:
            logger.info("autonomous_loop.episode_empty url=%s", url)
            self._emit_debug("episode_empty", {"url": url})
            return
        self._episode_repo_url = url
        self._episode_verdict = getattr(produced, "verdict", None)
        self._episode_scenes.extend(segments)
        logger.info(
            "autonomous_loop.episode_compiled url=%s scenes=%s verdict=%s",
            url, len(segments), getattr(self._episode_verdict, "score", None),
        )
        self._emit_debug("episode_compiled", {"url": url, "scenes": len(segments)})

    def _episode_url_diverged(self) -> bool:
        """True if the visible browser is no longer on the episode's repo.

        v1 episodes don't navigate, so divergence means something external
        moved the page (a stale reactive scene, a chat handoff). When that
        happens we drop the rest of the episode rather than fire its cues on
        the wrong page (Component 4 — the cheap URL-match guard)."""
        if not self._episode_repo_url:
            return False
        try:
            live = self._safe_visible_url()
        except Exception:  # noqa: BLE001
            return False
        if not live:
            return False
        return live.split("#")[0].rstrip("/") != self._episode_repo_url.split("#")[0].rstrip("/")

    async def _next_episode_scene(self) -> ScenePlannerResult | None:
        """Return the next pre-grounded episode scene, or None to fall back to
        the reactive planner."""
        if self._episode_scenes and self._episode_url_diverged():
            dropped = len(self._episode_scenes)
            self._episode_scenes.clear()
            self._episode_repo_url = ""
            logger.info("autonomous_loop.episode_url_diverged dropped=%s", dropped)
            self._emit_debug("episode_url_diverged", {"dropped": dropped})
            return None
        if not self._episode_scenes:
            await self._compile_next_episode()
        if not self._episode_scenes:
            return None
        seg = self._episode_scenes.popleft()
        return self._wrap_episode_scene(seg)

    def _wrap_episode_scene(self, seg: SegmentPlan) -> ScenePlannerResult:
        request = BrowserSceneRequest(
            url=self._episode_repo_url,
            topic=seg.title,
            fallback_url=self._config.fallback_url,
            source_label="episode",
        )
        return ScenePlannerResult(
            request=request,
            plan=seg,
            raw_response="",
            used_fallback=False,
            scene_attempt_count=1,
        )
```

(`BrowserSceneRequest`, `ScenePlannerResult`, `SegmentPlan`, `deque` are already imported in `autonomous_loop.py`.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: PASS (all episode-wiring tests).

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report: every file changed/created, the full summary line (must stay fully green), and confirm reactive behavior is unchanged when `episode_mode=False` (the branch is skipped entirely).

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements spec Phase 4 — thin episode queue feeding the existing slot/pusher behind `episode_mode`; one author call per episode (the producer is called once, N scenes pop individually — the "compile_call_count == 1" intent); reactive fallback on failure/empty; URL-match divergence guard (Component 4, cheap version); `CommitQueue.discard` (Landmine #6).
- **Placeholder scan:** none — full code in every step.
- **Type consistency:** `episode_producer` is an async `url -> ProducedEpisode`; `_compile_next_episode` reads `.segments`/`.verdict` defensively (`getattr`); `_next_episode_scene` returns `ScenePlannerResult | None` (matches `_plan_one_scene`'s return); `_wrap_episode_scene` builds `ScenePlannerResult(request=BrowserSceneRequest, plan=SegmentPlan, ...)` matching the live dataclasses.
- **Reactive safety:** the only change to the reactive flow is a guarded branch at the very top of `_plan_one_scene` (`if self._config.episode_mode and self._episode_producer is not None`); with the default config it is never entered. `CommitQueue.discard` is purely additive. No change to the pusher/watcher/pipeline/runtime.
- **Known limitations (honest):** (1) Plan 4 plays exactly ONE seed episode then runs reactive — repo rotation is Plan 5. (2) The divergence guard is a coarse full-URL compare at scene-serve time (sufficient for single-page v1; the per-cue fire-time skip can come with repo-hopping). (3) `_episode_verdict` is stashed but not surfaced until Plan 7. (4) The wiring is unit-tested with fakes; an end-to-end live run (real capture + real LLM + browser) is the integration smoke before relying on it on stream.

---

## Next

Plan 5 — **Chat-queue transfer + seeding (operator priority: "from day one")**: cherry-pick `queue.html`/`ticker.html`/`producer_queue.py` + the `http_server.py` `/overlay/chat_queue` endpoint from `episode-system-archive`; wire `ChatRequestQueue` into the runner so it's passed to `AutonomousLoop`; replace `_next_episode_url` with **chat-queue-first → scout filler**; thread the submitter through the episode to the verdict; `mark_fired` on episode start. Then Plan 6 (memory), Plan 7 (verdict persistence + leaderboard + spoken-on-reveal).

## Execution Handoff

Plan 4 complete and saved. Options:
1. **Subagent-driven** (recommended) — fresh subagent per task, review between.
2. **Inline** — run Tasks 1–4 here with checkpoints.
3. **Write Plan 5 (chat transfer + seeding) next**.

Either build path: report-only, no commits.
