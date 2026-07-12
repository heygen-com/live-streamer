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
    loop._chat_queue = None
    loop._episode_producer = None
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None
    assert loop._config.episode_mode is True
    assert loop._episode_producer is None
    assert list(loop._episode_scenes) == []


# ─── Task 4: episode scene source + _plan_one_scene branch + URL guard ──────

import pytest  # noqa: E402

from showrunner.episode_author import Verdict  # noqa: E402
from showrunner.episode_pipeline import ProducedEpisode  # noqa: E402
from showrunner.segment_plan import SegmentPlan  # noqa: E402


def _episode_loop(producer, *, seed="https://github.com/foo/bar"):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = None  # Plan 5: chat-first selection sees no chat -> seed
    loop._chat_vibe_buffer = None  # chat-vibe disabled in these tests
    loop._episode_producer = producer
    loop._episode_producer_stream = None  # streaming variant — off for these tests
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._cold_open_done = True  # steady-state helper: skip boot cold-open
    loop._episode_verdict = None
    loop._episode_submitter = None  # Plan 5: chat submitter (None for seed)
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: seed  # live URL matches the episode repo
    # Streaming state (off — no stream task)
    import asyncio as _asyncio
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = _asyncio.Event()
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _seg(title: str) -> SegmentPlan:
    return SegmentPlan(title=title, narration=f"{title} narration long enough to count here.", cues=(), source="episode")


@pytest.mark.asyncio
async def test_next_episode_scene_serves_scenes_in_order_one_producer_call() -> None:
    calls = {"n": 0}

    async def producer(url, *, memory="", chat_messages=None, submitter=None):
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
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(segments=[_seg("only")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "only"   # episode scene
    # queue now empty; seed already used -> no url -> None -> reactive fallback
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_returns_empty() -> None:
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(segments=[], verdict=Verdict(score=0, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # empty grounding -> reactive


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_raises() -> None:
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        raise RuntimeError("capture failed")

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # exception -> reactive


@pytest.mark.asyncio
async def test_url_divergence_clears_queue_and_falls_back() -> None:
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(segments=[_seg("a"), _seg("b")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "a"  # compiles, serves "a"
    # the visible browser moved off the episode repo before "b"
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    assert await loop._next_episode_scene() is None              # diverged -> drop + fallback
    assert list(loop._episode_scenes) == []                      # queue cleared


@pytest.mark.asyncio
async def test_url_divergence_force_navigates_and_continues_when_executor_present() -> None:
    """Regression for 2026-05-29: when the divergence guard fires (visible
    browser is on the wrong page), don't drop the entire authored episode —
    force-navigate the executor to the expected URL and keep serving
    queued scenes. This recovers from the cascade where a transition's
    click cue never fired (audio stalled, etc.) without losing the episode."""
    from showrunner.cues import BrowserCue

    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(
            segments=[_seg("a"), _seg("b"), _seg("c")],
            verdict=Verdict(score=10, line="x"), repo_url=url,
        )

    loop = _episode_loop(producer)

    # Stub executor: records the navigate call and (after navigation)
    # the visible URL "moves" to the target. Tracks calls for assertion.
    executed_cues: list[BrowserCue] = []

    class _StubExecutor:
        async def execute(self, cue):
            executed_cues.append(cue)
            # Simulate browser landing on the navigate target.
            visible_after_nav = cue.target
            loop._safe_visible_url = lambda: visible_after_nav  # type: ignore[assignment]
            return None

    loop._executor = _StubExecutor()

    # Serve scene "a" while visible URL matches — no divergence.
    a = await loop._next_episode_scene()
    assert a is not None and a.plan.title == "a"

    # Visible browser drifted off the episode repo (e.g. a transition
    # click never fired). Before the fix this dropped scenes b + c;
    # after, the executor is asked to navigate back to the expected URL.
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    b = await loop._next_episode_scene()
    assert b is not None and b.plan.title == "b", "queue must continue after recovery"

    # Executor must have been asked to navigate to the expected URL.
    assert len(executed_cues) == 1
    assert executed_cues[0].op == "navigate"
    assert executed_cues[0].target == loop._episode_repo_url

    # The remaining scene is still queued and served on the next call.
    c = await loop._next_episode_scene()
    assert c is not None and c.plan.title == "c"


@pytest.mark.asyncio
async def test_url_divergence_drops_when_recovery_navigate_fails() -> None:
    """If the force-navigate recovery itself fails (network error,
    unreachable URL), fall back to the original drop-everything
    behaviour rather than hanging the show on a broken state."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(
            segments=[_seg("a"), _seg("b")],
            verdict=Verdict(score=10, line="x"), repo_url=url,
        )

    loop = _episode_loop(producer)

    class _FailingExecutor:
        async def execute(self, cue):
            raise RuntimeError("simulated network failure")

    loop._executor = _FailingExecutor()

    # Serve scene "a" cleanly.
    a = await loop._next_episode_scene()
    assert a is not None and a.plan.title == "a"

    # Divergence + failed recovery → drop the rest.
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    result = await loop._next_episode_scene()
    assert result is None
    assert list(loop._episode_scenes) == []
    assert loop._episode_repo_url == ""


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


# ─── Finding 4 (2026-05-31): stale-visible guard must NOT block pre-grounded
#     episode scenes ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stale_visible_guard_does_not_block_ready_episode_scene() -> None:
    """Regression for the 42.8s text gap on 2026-05-31 (FlClash run).

    A page-changing transition (pick) was in-flight, making the visible
    browser "dirty". The planner's stale-visible guard then blocked the NEXT
    text push for 42.8s — even though the FlClash claim was already authored
    and grounded in `_episode_scenes`. The guard's job is to keep REACTIVE
    planning off a page that's mid-navigation; it must NOT hold pre-grounded
    episode scenes, whose text can reach HeyGen now (their browser cues fire
    later when the audio reaches them).

    This pins:
      * the exact precondition (dirty browser + a ready episode scene) that
        used to trigger the block,
      * the new bypass predicate the planner worker evaluates,
      * that serving the queued claim takes NO visible snapshot (no reactive
        fallback) and does NOT navigate to the future repo.
    """
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene

    TARGET = "https://github.com/chen08209/FlClash"
    BOARD = "https://github.com/trending"

    loop = _episode_loop(lambda url: None, seed=TARGET)
    loop._episode_repo_url = TARGET           # the episode/global repo (FlClash)
    loop._scene_episode_ctx = {}
    # During a transition the divergence guard is suppressed (the visible
    # browser is legitimately still on the board while the click lands).
    loop._episode_in_transitions = True
    loop._episode_in_transitions_set_at = loop._clock()
    # The visible browser is still on the trending board — the pick's click
    # cue has not fired yet, so the page is "about to change" (dirty).
    loop._safe_visible_url = lambda: BOARD

    # An in-flight, page-changing transition scene → the visible browser is dirty.
    class _EmptyEventLog:
        def by_type(self, *_a, **_k):
            return []  # no BROWSER_ACTION observed ⇒ the click cue has NOT fired

    loop._event_log = _EmptyEventLog()
    loop._in_flight = {
        "pick-seg": _PushedScene(
            segment_id="pick-seg",
            target_actions=1,
            pushed_at=loop._clock(),
            title="pick",
            used_fallback=False,
            blocks_additional_push=True,        # page-changing cue queued
            projected_url=TARGET,
            episode_repo_url_snapshot=TARGET,
        )
    }

    # The FlClash claim is already authored + grounded, bound to FlClash ctx.
    claim = SegmentPlan(
        title="claim",
        narration="FlClash claim narration long enough to count here.",
        cues=(),
        source="episode",
    )
    loop._episode_append(claim, _EpisodeCtx(repo_url=TARGET, submitter=None))

    # An executor that records any snapshot (reactive) or execute (navigate) call.
    calls = {"snapshot": 0, "execute": []}

    async def _snapshot():  # pragma: no cover - must NOT be called
        calls["snapshot"] += 1
        raise AssertionError("reactive snapshot must not run while a pre-grounded scene is ready")

    async def _execute(cue):  # records any navigation attempt
        calls["execute"].append(getattr(cue, "op", None))
        return None

    loop._executor = type("E", (), {"snapshot": staticmethod(_snapshot), "execute": staticmethod(_execute)})()
    loop._pending_preflight_page = None

    # Precondition the planner worker sees: the browser IS dirty AND a
    # pre-grounded scene is ready AND there's no preflight to plan from.
    assert loop._visible_browser_dirty_reason() is not None
    assert loop._has_ready_episode_scene() is True
    assert loop._pending_preflight_page is None
    # The NEW guard predicate (dirty & no-preflight & ready) ⇒ bypass the block.
    bypass = (
        loop._visible_browser_dirty_reason() is not None
        and loop._pending_preflight_page is None
        and loop._has_ready_episode_scene()
    )
    assert bypass is True

    # Serving the queued claim is snapshot-free and does not navigate.
    result = await loop._plan_one_scene()
    assert result is not None
    assert result.plan.title == "claim"
    assert result.request.url == TARGET
    assert calls["snapshot"] == 0                  # no reactive fallback
    assert calls["execute"] == []                  # no navigation to the future repo
    assert list(loop._episode_scenes) == []        # the claim was served, not held


@pytest.mark.asyncio
async def test_divergence_suppressed_while_transition_navigation_pending_old_repo_visible() -> None:
    """Fix 1 (2026-05-31): divergence recovery must be suppressed whenever a
    browse/pick transition is queued/in-flight — even when the visible browser
    is still the OLD repo (not yet /trending). Reproduces the Hermes ->
    train-llm -> /trending -> train-llm flash: recovery navigated to the target
    before the browse/pick had run. The browse/pick cues own the navigation."""
    from showrunner.autonomous_loop import _EpisodeCtx
    from showrunner.cues import BrowserCue
    from showrunner.segment_plan import SegmentCue

    OLD = "https://github.com/owner/hermes"
    NEW = "https://github.com/owner/train-llm"
    loop = _episode_loop(lambda url: None, seed=NEW)
    loop._episode_repo_url = NEW                  # compile-ahead set global to NEW
    loop._scene_episode_ctx = {}
    loop._episode_in_transitions = False          # the 45s flag already cleared
    loop._episode_in_transitions_set_at = None
    loop._safe_visible_url = lambda: OLD          # STILL on the old repo
    loop._in_flight = {}

    browse = SegmentPlan(
        title="browse", narration="back to the board narration long enough here.",
        cues=(SegmentCue(anchor="board", cue=BrowserCue(op="navigate", target="https://github.com/trending")),),
        source="episode",
    )
    pick = SegmentPlan(
        title="pick", narration="train-llm it is narration long enough here.",
        cues=(SegmentCue(anchor="it is", cue=BrowserCue(op="click", target='css=a[href$="/owner/train-llm"]')),),
        source="episode",
    )
    loop._episode_append(browse, _EpisodeCtx(repo_url=NEW, submitter=None))
    loop._episode_append(pick, _EpisodeCtx(repo_url=NEW, submitter=None))

    navigated: list = []

    async def _execute(cue):  # pragma: no cover - must NOT be called
        navigated.append(getattr(cue, "op", None))
        return None

    loop._executor = type("E", (), {"execute": staticmethod(_execute)})()
    events: dict = {}
    loop._emit_debug = lambda ev, payload: events.setdefault(ev, payload)

    # Diverged (visible OLD != global NEW) AND a transition is pending.
    assert loop._episode_url_diverged() is True
    assert loop._transition_navigation_pending() is True

    result = await loop._next_episode_scene()
    assert result is not None and result.plan.title == "browse"  # served the head
    assert navigated == []                                        # NO force-navigate to NEW
    assert "divergence_transition_pending_suppressed" in events


@pytest.mark.asyncio
async def test_transition_does_not_force_navigate_from_trending_while_pick_pending() -> None:
    """Issue 2 (2026-05-31): on /trending with the pick's click still pending,
    the divergence guard must NOT force-navigate to the next repo (the
    teleport-not-browse yank). This must hold even when the 45s wall-clock
    transition flag has already expired (`_episode_in_transitions=False`) —
    suppression is keyed off the cue LIFECYCLE, not the timeout."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    from showrunner.cues import BrowserCue

    TARGET = "https://github.com/codecrafters-io/build-your-own-x"

    loop = _episode_loop(lambda url: None, seed=TARGET)
    loop._episode_repo_url = TARGET
    loop._scene_episode_ctx = {}
    loop._episode_in_transitions = False  # the 45s flag already timed out
    loop._episode_in_transitions_set_at = None
    loop._safe_visible_url = lambda: "https://github.com/trending"  # still on board

    # The pick (page-changing click) is in-flight; its click hasn't landed yet.
    loop._event_log = type("EL", (), {"by_type": staticmethod(lambda *a, **k: [])})()
    loop._in_flight = {
        "pick-seg": _PushedScene(
            segment_id="pick-seg",
            target_actions=1,
            pushed_at=loop._clock(),
            title="pick",
            used_fallback=False,
            blocks_additional_push=True,        # the pending click
            projected_url=TARGET,
            episode_repo_url_snapshot=TARGET,
        )
    }

    # The next repo's claim is already grounded and queued.
    claim = SegmentPlan(
        title="claim", narration="Build Your Own X claim narration long enough here.",
        cues=(), source="episode",
    )
    loop._episode_append(claim, _EpisodeCtx(repo_url=TARGET, submitter=None))

    navigated: list[str] = []

    async def _execute(cue):  # pragma: no cover - must NOT be called
        navigated.append(getattr(cue, "op", None))
        return None

    loop._executor = type("E", (), {"execute": staticmethod(_execute)})()

    # Precondition: divergence WOULD fire (visible != target, flag off), and the
    # browse-pending lifecycle gate is active.
    assert loop._episode_url_diverged() is True
    assert loop._browsing_trending_with_pending_pick() is True

    result = await loop._next_episode_scene()
    assert result is not None and result.plan.title == "claim"
    assert navigated == []                       # NO force-navigate / teleport
    assert loop._safe_visible_url() == "https://github.com/trending"  # still browsing


def test_leaderboard_persists_on_verdict_audio_complete_not_cue_completion() -> None:
    """#1 (2026-05-31): the leaderboard row must NOT appear until the verdict
    scene's AUDIO is done (the score is the last sentence) — completing on
    cue-observation fired ~2s before the spoken number. Row absent before
    audio-complete, present immediately after."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    from showrunner.episode_author import Verdict as _V
    from showrunner.events import EventType as _ET

    class _EL:
        def __init__(self):
            self.appended = []
        def by_type(self, etype, limit=500):
            if etype == _ET.BROWSER_ACTION:
                # One observed CUE for the verdict segment (cue-completion).
                return [{"segment_id": "v",
                         "payload": {"marker_type": "CUE", "cue": {"op": "point", "target": "x"}}}]
            return []
        def append(self, event):
            self.appended.append(event)

    class _VS:
        def __init__(self):
            self.records = []
        def record(self, *, repo, score, verdict_line="", submitter=None):
            self.records.append((repo, score))
            return True

    loop = _episode_loop(lambda url: None, seed="https://github.com/a/b")
    loop._event_log = _EL()
    loop._verdict_store = _VS()
    loop._persisted_verdict_segment_ids = set()
    loop._episode_verdict_persisted = False
    loop._episode_in_transitions = False
    loop._show_conversation = None
    loop._safe_visible_url = lambda: "https://github.com/a/b"
    import time as _t
    loop._clock = _t.monotonic
    from types import SimpleNamespace
    loop._state = SimpleNamespace(scenes_completed=0, consecutive_browser_failures=0)

    t0 = loop._clock()
    pushed = _PushedScene(
        segment_id="v", target_actions=1, pushed_at=t0, title="verdict",
        used_fallback=False, blocks_additional_push=False,
        estimated_speech_sec=20.0, first_observed_at=t0,  # speech reached it now
        episode_ctx=_EpisodeCtx(repo_url="https://github.com/a/b", submitter=None,
                                verdict=_V(score=63, line="Sixty-three.")),
    )
    loop._in_flight = {"v": pushed}

    # BEFORE audio-complete (cues observed, but only ~2s into a 20s scene):
    # the row must NOT exist yet, and the scene stays in-flight.
    loop._resolve_in_flight_once(now=t0 + 2.0)
    assert loop._verdict_store.records == []        # not persisted before the score
    assert "v" in loop._in_flight                   # held, not completed

    # AFTER audio-complete (past first_observed_at + estimated_speech_sec):
    loop._resolve_in_flight_once(now=t0 + 21.0)
    assert loop._verdict_store.records == [("a/b", 63)]   # persisted just after the score
    assert "v" not in loop._in_flight                     # now completed


def test_compiled_spoken_text_humanizes_slug_for_logs() -> None:
    """Gap 2 (2026-05-31): pushed-scene metadata + conversation log must store
    the SPOKEN text (slug-humanized), not raw narration — otherwise logs show
    'anthropics / skills' even though TTS got the cleaned text. `spoken_text`
    on _PushedScene and show_conversation both flow through this helper."""
    from showrunner.autonomous_loop import _compiled_spoken_text
    from showrunner.cues import BrowserCue
    from showrunner.segment_plan import SegmentCue

    plan = SegmentPlan(
        title="claim",
        narration="Anthropic shipped anthropics / skills, and anthropics/skills again, today.",
        cues=(
            SegmentCue(
                anchor="anthropics / skills",
                cue=BrowserCue(op="point", target="anthropics/skills"),
            ),
        ),
        source="episode",
    )
    spoken = _compiled_spoken_text(plan)
    assert "anthropics / skills" not in spoken   # spaced form gone
    assert "anthropics/skills" not in spoken      # compact (known) form gone
    assert "skills" in spoken


@pytest.mark.asyncio
async def test_has_ready_episode_scene_predicate() -> None:
    """`_has_ready_episode_scene` is the bypass key: True only in episode mode
    with a queued pre-grounded scene; False when reactive or the deque empty."""
    loop = _episode_loop(lambda url: None)
    assert loop._has_ready_episode_scene() is False   # episode mode, empty deque
    loop._episode_scenes.append(
        SegmentPlan(title="x", narration="x narration long enough here.", cues=(), source="episode")
    )
    assert loop._has_ready_episode_scene() is True
    loop._config = AutonomousLoopConfig(episode_mode=False)
    assert loop._has_ready_episode_scene() is False   # reactive mode never bypasses


# ─── Issue 5 (2026-05-31): quick chat-repo pending ack in episode mode ───────


@pytest.mark.asyncio
async def test_chat_repo_gets_quick_pending_ack_without_consuming_row() -> None:
    """A repo dropped in chat mid-roast gets ONE short no-cue ack queued at the
    tail (does not interrupt the current roast), the chat row is NOT consumed
    (mark_fired untouched — the selector still makes it the next episode), and
    re-running does not double-ack."""
    from showrunner.autonomous_loop import _CHAT_PENDING_ACK_LINES

    class _Head:
        id = 11
        twitch_user = "sam"
        github_url = "https://github.com/codecrafters-io/build-your-own-x"
        github_repo = "codecrafters-io/build-your-own-x"
        ack_source = "llm"
        ack_text = "..."

    class _Q:
        def __init__(self, head):
            self._head = head
            self.fired: list[int] = []
        def peek_head(self):
            return self._head
        def mark_fired(self, rid):
            self.fired.append(rid)

    loop = _episode_loop(lambda url: None, seed="https://github.com/cur/roast")
    loop._episode_repo_url = "https://github.com/cur/roast"  # the repo we're on
    loop._scene_episode_ctx = {}
    loop._chat_queue = _Q(_Head())
    loop._chat_acked_ids = set()

    await loop._maybe_enqueue_chat_ack()
    await loop._maybe_enqueue_chat_ack()  # idempotent — must not double-ack

    acks = [p for p in loop._episode_scenes if p.title == "chat_ack_pending"]
    assert len(acks) == 1                              # exactly one ack
    assert acks[0].cues == ()                          # no cues — doesn't move the browser
    assert "build your own x" in acks[0].narration.lower()  # repo named, no slash
    assert "/" not in acks[0].narration                # never speaks the slug form
    assert loop._chat_queue.fired == []                # row NOT consumed (still next episode)
    assert loop._chat_acked_ids == {11}


@pytest.mark.asyncio
class _AckHead:
    def __init__(self, *, id=9, url="https://github.com/owner/requested",
                 repo="owner/requested", ack_source="llm"):
        self.id = id
        self.twitch_user = "kit"
        self.github_url = url
        self.github_repo = repo
        self.ack_source = ack_source
        self.ack_text = "..."


class _AckQueue:
    def __init__(self, head):
        self._head = head
        self.fired: list[int] = []
    def peek_head(self):
        return self._head


def _chat_priority_loop(cur="https://github.com/cur/repo"):
    loop = _episode_loop(lambda url: None, seed=cur)
    loop._episode_repo_url = "https://github.com/next/trending"  # compile-ahead overwrote global
    loop._scene_episode_ctx = {}
    loop._chat_acked_ids = set()
    loop._chat_queue = _AckQueue(_AckHead())
    loop._compile_ahead_task = None
    return loop


@pytest.mark.asyncio
async def test_chat_request_preempts_autonomous_future_scenes() -> None:
    """Tests 1 & 2 (2026-05-31): a pending chat repo discards already-queued
    AUTONOMOUS (house/trending) future scenes and does NOT touch current-repo
    scenes — and restores the global repo to what's playing."""
    from showrunner.autonomous_loop import _EpisodeCtx
    CUR = "https://github.com/cur/repo"
    NEXT = "https://github.com/next/trending"
    loop = _chat_priority_loop(CUR)

    cur_a = SegmentPlan(title="install", narration="cur a narration long enough here.", cues=(), source="episode")
    cur_b = SegmentPlan(title="verdict", narration="cur b narration long enough here.", cues=(), source="episode")
    auto_a = SegmentPlan(title="browse", narration="auto a narration long enough here.", cues=(), source="episode")
    auto_b = SegmentPlan(title="claim", narration="auto b narration long enough here.", cues=(), source="episode")
    loop._episode_append(cur_a, _EpisodeCtx(repo_url=CUR, submitter=None))
    loop._episode_append(cur_b, _EpisodeCtx(repo_url=CUR, submitter=None))
    loop._episode_append(auto_a, _EpisodeCtx(repo_url=NEXT, submitter=None))  # autonomous
    loop._episode_append(auto_b, _EpisodeCtx(repo_url=NEXT, submitter=None))  # autonomous

    await loop._maybe_enqueue_chat_ack()

    titles = [p.title for p in loop._episode_scenes]
    # Autonomous NEXT scenes gone; current scenes kept; ack FRONT-spliced
    # (2026-06-02) so it's the next thing spoken, not after the episode wraps.
    assert titles == ["chat_ack_pending", "install", "verdict"]
    # Globals restored to what's playing so divergence can't chase the dropped repo.
    assert loop._episode_repo_url == CUR
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_chat_ack_placement_deterministic_with_two_inflight_repos() -> None:
    """Determinism (2026-05-31): with MULTIPLE in-flight repos, the preemption
    must not depend on set iteration order. A queued scene for a SECOND in-flight
    repo (a transition that already started) is KEPT (not discarded as
    autonomous), regardless of which in-flight repo is 'current'. The ack is
    front-spliced (2026-06-02)."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    CUR = "https://github.com/cur/repo"
    NEXT = "https://github.com/next/repo"
    loop = _chat_priority_loop(CUR)
    loop._episode_repo_url = NEXT

    # Two repos in flight: CUR (older) finishing, NEXT (newer) just started.
    loop._in_flight = {
        "cur-final": _PushedScene(
            segment_id="cur-final", target_actions=1, pushed_at=1.0,
            title="verdict", used_fallback=False, episode_repo_url_snapshot=CUR,
        ),
        "next-first": _PushedScene(
            segment_id="next-first", target_actions=1, pushed_at=2.0,
            title="claim", used_fallback=False, episode_repo_url_snapshot=NEXT,
        ),
    }
    # A queued scene for the SECOND in-flight repo (NEXT) — must be KEPT.
    queued_next = SegmentPlan(title="install", narration="next install narration long here.", cues=(), source="episode")
    loop._episode_append(queued_next, _EpisodeCtx(repo_url=NEXT, submitter=None))

    from showrunner.autonomous_loop import _normalize_url_for_match
    # Oldest in-flight is deterministically the current repo.
    assert loop._currently_playing_repo() == CUR
    # Keep-set spans BOTH in-flight repos (normalized) regardless of order.
    keep = loop._chat_keep_repos(loop._currently_playing_repo())
    assert keep == {_normalize_url_for_match(CUR), _normalize_url_for_match(NEXT)}

    await loop._maybe_enqueue_chat_ack()

    titles = [p.title for p in loop._episode_scenes]
    # Queued NEXT scene kept (NEXT is in-flight); ack FRONT-spliced, every run.
    assert titles == ["chat_ack_pending", "install"]


@pytest.mark.asyncio
async def test_chat_preempt_uses_inflight_repo_when_deque_is_only_future_scenes() -> None:
    """Boundary bug (2026-05-31): when the current episode's final scene is
    already IN-FLIGHT and the deque holds ONLY future autonomous scenes,
    `_currently_playing_repo` must prefer the in-flight repo (CUR) over the
    queued head (NEXT). Otherwise NEXT looks 'current' and the autonomous scenes
    survive, so the chat repo never becomes next."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    CUR = "https://github.com/cur/repo"
    NEXT = "https://github.com/next/trending"
    loop = _chat_priority_loop(CUR)
    loop._episode_repo_url = NEXT  # compile-ahead overwrote the global to NEXT

    # Current episode's last scene is already pushed/in-flight on CUR.
    loop._in_flight = {
        "cur-final": _PushedScene(
            segment_id="cur-final", target_actions=1, pushed_at=loop._clock(),
            title="verdict", used_fallback=False,
            episode_repo_url_snapshot=CUR,
        )
    }
    # The deque holds ONLY the future autonomous (trending) scenes.
    auto_a = SegmentPlan(title="browse", narration="auto a narration long enough here.", cues=(), source="episode")
    auto_b = SegmentPlan(title="claim", narration="auto b narration long enough here.", cues=(), source="episode")
    loop._episode_append(auto_a, _EpisodeCtx(repo_url=NEXT, submitter=None))
    loop._episode_append(auto_b, _EpisodeCtx(repo_url=NEXT, submitter=None))

    assert loop._currently_playing_repo() == CUR  # in-flight wins over head

    await loop._maybe_enqueue_chat_ack()

    titles = [p.title for p in loop._episode_scenes]
    assert titles == ["chat_ack_pending"]          # autonomous NEXT scenes discarded
    assert loop._episode_repo_url == CUR           # global restored to what's playing
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_chat_request_keeps_already_queued_chat_scenes() -> None:
    """Test 3 (2026-05-31): already-queued chat/viewer-submitted scenes (their
    ctx carries a submitter) are NOT discarded by the preemption — only
    autonomous future scenes are."""
    from showrunner.autonomous_loop import _EpisodeCtx
    CUR = "https://github.com/cur/repo"
    NEXT = "https://github.com/next/trending"
    OTHER_CHAT = "https://github.com/bob/submission"
    loop = _chat_priority_loop(CUR)

    cur_a = SegmentPlan(title="install", narration="cur a narration long enough here.", cues=(), source="episode")
    auto_a = SegmentPlan(title="browse", narration="auto narration long enough here.", cues=(), source="episode")
    chat_x = SegmentPlan(title="claim", narration="chat narration long enough here.", cues=(), source="episode")
    loop._episode_append(cur_a, _EpisodeCtx(repo_url=CUR, submitter=None))
    loop._episode_append(auto_a, _EpisodeCtx(repo_url=NEXT, submitter=None))       # autonomous → drop
    loop._episode_append(chat_x, _EpisodeCtx(repo_url=OTHER_CHAT, submitter="bob"))  # chat → keep

    await loop._maybe_enqueue_chat_ack()

    titles = [p.title for p in loop._episode_scenes]
    # auto_a discarded; cur_a + chat_x kept; ack FRONT-spliced (next spoken).
    assert "browse" not in titles
    assert titles == ["chat_ack_pending", "install", "claim"]
    # The kept chat scene still has its submitter ctx.
    _, sub, _ = loop._episode_snapshot_for(chat_x)
    assert sub == "bob"


@pytest.mark.asyncio
async def test_chat_request_cancels_inflight_autonomous_compile_ahead() -> None:
    """A pending chat repo cancels an in-flight autonomous compile-ahead so it
    can't keep appending trending scenes, and marks the stream complete so the
    chat-first selector compiles the requested repo next."""
    import asyncio as _aio
    from showrunner.autonomous_loop import _EpisodeCtx
    CUR = "https://github.com/cur/repo"
    loop = _chat_priority_loop(CUR)
    cur_a = SegmentPlan(title="install", narration="cur a narration long enough here.", cues=(), source="episode")
    loop._episode_append(cur_a, _EpisodeCtx(repo_url=CUR, submitter=None))

    async def _slow():
        await _aio.sleep(10)

    loop._compile_ahead_task = _aio.create_task(_slow())
    await _aio.sleep(0)  # let it start

    await loop._maybe_enqueue_chat_ack()
    await _aio.sleep(0)  # let the cancellation propagate

    assert loop._compile_ahead_task.cancelled() or loop._compile_ahead_task.done()
    assert loop._episode_stream_complete is True
    assert loop._episode_repo_url == CUR


@pytest.mark.asyncio
async def test_chat_pending_ack_skipped_for_repo_being_roasted_and_bad_url() -> None:
    """No teaser ack when the dropped repo is the one already on screen, nor for
    a bad URL (that goes through the selector's apology path)."""
    class _Head:
        def __init__(self, url, repo, ack_source="llm"):
            self.id = 1
            self.twitch_user = "x"
            self.github_url = url
            self.github_repo = repo
            self.ack_source = ack_source
            self.ack_text = "..."

    class _Q:
        def __init__(self, head):
            self._head = head
        def peek_head(self):
            return self._head

    # Same repo as currently roasting → no ack.
    loop = _episode_loop(lambda url: None, seed="https://github.com/a/b")
    loop._episode_repo_url = "https://github.com/a/b"
    loop._scene_episode_ctx = {}
    loop._chat_acked_ids = set()
    loop._chat_queue = _Q(_Head("https://github.com/a/b", "a/b"))
    await loop._maybe_enqueue_chat_ack()
    assert [p for p in loop._episode_scenes if p.title == "chat_ack_pending"] == []

    # Bad URL → no teaser ack.
    loop._chat_queue = _Q(_Head("https://github.com/x/dead", "x/dead", ack_source="template_bad_url"))
    await loop._maybe_enqueue_chat_ack()
    assert [p for p in loop._episode_scenes if p.title == "chat_ack_pending"] == []


# ─── Plan 5: chat-first episode seeding ────────────────────────────────

from showrunner.chat_request_queue import ChatRequest  # noqa: E402


class FakeChatQueue:
    def __init__(self, head: ChatRequest | None = None) -> None:
        self._head = head
        self.fired: list[int] = []
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self) -> ChatRequest | None:
        return self._head

    def peek_at(self, offset: int) -> ChatRequest | None:
        # FakeChatQueue is single-head; offset 0 returns head, anything else None.
        return self._head if offset == 0 else None

    def mark_fired(self, rid: int) -> None:
        self.fired.append(rid)
        self._head = None

    def mark_skipped(self, rid: int, reason: str) -> None:
        self.skipped.append((rid, reason))
        self._head = None


def _chat_req(*, repo="vercel/next.js", user="alex", source="template", rid=7) -> ChatRequest:
    return ChatRequest(
        id=rid,
        twitch_user=user,
        twitch_msg_id="m1",
        github_url=f"https://github.com/{repo}",
        github_repo=repo,
        ack_text=f"{user} dropped {repo} in chat. Let's see what it claims.",
        ack_source=source,
    )


def _seeding_loop(*, chat_head=None, producer=None, seed=""):
    """Minimal AutonomousLoop with just enough state to drive
    `_select_next_episode_source` / `_compile_next_episode` / `_next_episode_scene`."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = FakeChatQueue(head=chat_head)
    loop._chat_vibe_buffer = None  # chat-vibe disabled in these tests
    loop._episode_producer = producer
    loop._episode_producer_stream = None  # one-shot path; streaming tests use _streaming_loop
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._cold_open_done = True  # steady-state helper: skip boot cold-open
    loop._episode_verdict = None
    loop._episode_submitter = None
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
    loop._on_debug_event = None
    # divergence guard reads this; the seeding tests stay on the episode page.
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
    # Streaming state (off — no stream task)
    import asyncio as _asyncio
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = _asyncio.Event()
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _roast(*titles):
    return [
        SegmentPlan(
            title=t, narration=f"{t} narration long enough to count here.",
            cues=(), source="episode",
        )
        for t in titles
    ]


@pytest.mark.asyncio
async def test_chat_repo_becomes_episode_with_submitter_threaded_to_producer() -> None:
    """A pending chat repo becomes a full episode. 2026-05-29: the template
    chat-ack scene is gone — the LLM-authored opener handles the named
    acknowledgement via the `submitter` payload field. Test verifies the
    producer was called with the submitter and the chat row was marked
    fired exactly once."""
    produced_for: dict[str, str | None] = {}

    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        produced_for["url"] = url
        produced_for["submitter"] = submitter
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(score=28, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)

    first = await loop._next_episode_scene()   # compiles
    # FIRST scene is the producer's first roast scene (no template ack).
    assert first is not None
    assert first.plan.title == "claim"
    # The producer captured the chat repo + the submitter handle.
    assert produced_for["url"] == "https://github.com/vercel/next.js"
    assert produced_for["submitter"] == "alex"
    # Submitter + verdict threaded for Plan 7.
    assert loop._episode_submitter == "alex"
    assert loop._episode_verdict is not None
    assert loop._episode_verdict.score == 28
    # The remaining roast scene serves next, in order.
    s2 = await loop._next_episode_scene()
    assert s2 is not None and s2.plan.title == "verdict"
    # Chat row marked fired exactly once.
    assert loop._chat_queue.fired == [7]
    assert loop._chat_queue.skipped == []


@pytest.mark.asyncio
async def test_bad_chat_url_queues_apology_and_marks_skipped() -> None:
    """template_bad_url: apology scene only (no navigate, no production),
    `mark_skipped` called, producer never invoked."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):  # pragma: no cover - must not run
        raise AssertionError("producer must not run for a bad url")

    loop = _seeding_loop(chat_head=_chat_req(source="template_bad_url"), producer=producer)
    scene = await loop._next_episode_scene()

    assert scene is not None
    # Apology came out — source label was the ack scene's source.
    assert scene.plan.source in ("template_bad_url", "chat_ack")
    # No navigate cue (the repo is dead).
    assert all(c.cue.op != "navigate" for c in scene.plan.cues)
    # mark_skipped fired with id 7, mark_fired did NOT.
    assert loop._chat_queue.skipped and loop._chat_queue.skipped[0][0] == 7
    assert loop._chat_queue.fired == []
    # Submitter not threaded (the apology isn't a roast); verdict is None.
    assert loop._episode_verdict is None


@pytest.mark.asyncio
async def test_empty_chat_queue_falls_back_to_reactive() -> None:
    """No chat head + no seed ⇒ no episode source ⇒ None (reactive)."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):  # pragma: no cover - must not run
        raise AssertionError("no chat, no seed -> no production")

    loop = _seeding_loop(chat_head=None, producer=producer, seed="")
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_seed_used_when_chat_empty() -> None:
    """No chat head but a seed URL ⇒ produce the seed episode (no ack scene)."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        assert url == "https://github.com/seed/repo"
        return ProducedEpisode(
            segments=_roast("claim"),
            verdict=Verdict(score=15, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(chat_head=None, producer=producer, seed="https://github.com/seed/repo")
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.title == "claim"           # seed episode, no ack first
    assert loop._episode_submitter is None        # not a chat episode
    assert loop._chat_queue.fired == []           # no chat row touched


@pytest.mark.asyncio
async def test_planner_worker_skips_reactive_chat_dequeue_in_episode_mode() -> None:
    """In episode mode the reactive `_maybe_dequeue_chat_request` path is OFF
    (the episode seeding owns chat). In reactive mode it stays ON."""
    loop = _seeding_loop(chat_head=_chat_req(), producer=None)
    assert loop._reactive_chat_enabled() is False
    loop._config = AutonomousLoopConfig(episode_mode=False)
    assert loop._reactive_chat_enabled() is True


@pytest.mark.asyncio
async def test_chat_repo_used_even_when_seed_is_set() -> None:
    """Chat queue WINS over the configured seed — that's the whole point."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(
            segments=_roast("verdict"),
            verdict=Verdict(score=20, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(
        chat_head=_chat_req(repo="some/chat-repo"),
        producer=producer,
        seed="https://github.com/seed/notused",
    )
    first = await loop._next_episode_scene()
    assert first is not None
    # 2026-05-29: no template ack scene anymore — first scene is the
    # producer's first roast scene for the CHAT URL (not the seed).
    assert first.plan.source == "episode"
    # episode_repo_url is the chat repo (NOT the seed).
    assert loop._episode_repo_url == "https://github.com/some/chat-repo"
    # The seed wasn't consumed.
    assert loop._episode_seeded is False


@pytest.mark.asyncio
async def test_chat_repo_produce_failure_falls_back_to_reactive_after_ack() -> None:
    """When the producer raises on a good chat URL, the ack still
    fires (mark_fired records that we acked) but no roast scenes are queued.
    Subsequent calls return None ⇒ reactive."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        raise RuntimeError("capture failed")

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)
    first = await loop._next_episode_scene()
    # producer failed -> episode_empty path -> NO ack queued either.
    # (We don't want a bare ack with no roast; reactive picks back up.)
    assert first is None
    # mark_fired was NOT called (no scenes queued => no firing recorded).
    assert loop._chat_queue.fired == []
    assert loop._chat_queue.skipped == []


# ─── Streaming variant ──────────────────────────────────────────────────

import asyncio  # noqa: E402


def _streaming_loop(*, chat_head=None, producer_stream=None, seed=""):
    """Minimal AutonomousLoop with the streaming-producer wiring set up.

    Mirrors `_seeding_loop` but adds the streaming state and binds
    `episode_producer_stream` so `_compile_next_episode` routes to the
    streaming path."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = FakeChatQueue(head=chat_head)
    loop._chat_vibe_buffer = None  # chat-vibe disabled in these tests
    loop._episode_producer = None  # streaming-only loop
    loop._episode_producer_stream = producer_stream
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._cold_open_done = True  # steady-state helper: skip boot cold-open
    loop._episode_verdict = None
    loop._episode_submitter = None
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
    # Streaming state.
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = asyncio.Event()
    # Sub-second timeouts so the stall + first-scene-timeout tests don't
    # actually wait 12s / 60s of wall time.
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _stream_scene(title: str) -> SegmentPlan:
    return SegmentPlan(
        title=title, narration=f"{title} narration long enough to count here.",
        cues=(), source="episode",
    )


@pytest.mark.asyncio
async def test_streaming_chat_episode_serves_streamed_scenes_with_submitter() -> None:
    """Streaming path with chat URL. 2026-05-29: no template ack scene
    anymore — `submitter` is threaded through to the producer so the
    LLM-authored opener names them, and the visible-browser navigate
    fires immediately in the background (not as a word-anchored cue)."""
    captured: dict[str, str | None] = {}
    yielded: list[str] = []

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        captured["url"] = url
        captured["submitter"] = submitter
        async def _agen():
            yielded.append(f"open:{url}")
            for title in ("claim", "install", "verdict"):
                yielded.append(f"scene:{title}")
                yield _stream_scene(title)
            yield Verdict(score=42, line="Mid.")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    # First call: triggers compile_streaming. Background task streams scenes.
    # No template ack is appended sync anymore — the first served scene is
    # the producer's first roast scene.
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.source == "episode"
    assert first.plan.title == "claim"
    # Submitter threaded to the producer.
    assert captured["url"] == "https://github.com/vercel/next.js"
    assert captured["submitter"] == "alex"

    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    titles = []
    for _ in range(3):
        ev = await loop._next_episode_scene()
        if ev is None:
            break
        titles.append(ev.plan.title)
    # Remaining roast scenes (after the first served above) serve in order.
    assert titles == ["install", "verdict"]

    # The verdict was captured from the stream.
    assert loop._episode_verdict is not None
    assert loop._episode_verdict.score == 42
    # The chat row was marked fired exactly once (on first scene arrival).
    assert loop._chat_queue.fired == [7]
    # Stream eventually completed.
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_streaming_seed_episode_waits_for_first_scene_before_returning() -> None:
    """Without a chat-ack the deque is empty at compile time. The streaming
    compile must block until the first scene arrives (otherwise the caller
    sees an empty deque and falls back to reactive immediately, wasting the
    work the LLM is doing in the background)."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            yield Verdict(score=5, line="Boilerplate.")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.title == "claim"
    assert loop._episode_repo_url == "https://github.com/foo/bar"
    assert loop._episode_submitter is None  # seed has no submitter


@pytest.mark.asyncio
async def test_streaming_url_divergence_cancels_stream_and_clears_queue() -> None:
    """If the visible browser moves off the episode repo, the streaming task
    is cancelled and the deque is cleared — we don't want scenes for a page
    we're no longer on to keep arriving in the background."""
    started = asyncio.Event()
    cancelled = {"n": 0}

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            started.set()
            try:
                # Block — simulate the LLM authoring scene 2 slowly.
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled["n"] += 1
                raise
            yield _stream_scene("install")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    first = await loop._next_episode_scene()  # ack
    assert first is not None
    # Wait for the stream to actually emit scene 1 so we know it's running.
    await loop._next_episode_scene()  # scene 1
    await started.wait()

    # §7+§8 — compile-ahead sets `_episode_in_transitions = True` during
    # compile to suppress divergence while the visible browser catches up
    # to a freshly-updated `_episode_repo_url`. By the time we're in mid-
    # roast (scene 1 streaming), `_mark_completed` for the ack scene would
    # have cleared the flag (its projected_url matched the chat repo URL).
    # The test doesn't run the watcher loop, so simulate the post-
    # transition state by clearing it manually.
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0

    # The user / a stale reactive scene moved the visible browser away.
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    result = await loop._next_episode_scene()
    assert result is None
    assert list(loop._episode_scenes) == []
    # Wait for cancellation propagation.
    if loop._episode_stream_task is not None:
        try:
            await loop._episode_stream_task
        except (asyncio.CancelledError, Exception):
            pass
    assert cancelled["n"] == 1


@pytest.mark.asyncio
async def test_streaming_empty_stream_does_not_mark_fired() -> None:
    """If the producer yields no scenes (e.g., capture succeeded but the LLM
    response failed to parse), `mark_fired` MUST NOT be called — the chat row
    stays pending for the next iteration.

    2026-05-29: with the template chat-ack scene removed, an empty stream
    means NOTHING gets served at all — the next call to `_next_episode_scene`
    returns None and reactive picks back up. Chat row stays pending."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            return
            yield  # pragma: no cover - unreachable
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    result = await loop._next_episode_scene()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    # Nothing served (no template ack, no roast scenes), chat row not fired.
    assert result is None
    assert loop._chat_queue.fired == []
    assert loop._chat_queue.skipped == []


@pytest.mark.asyncio
async def test_streaming_compile_is_skipped_while_a_stream_is_already_in_flight() -> None:
    """A second `_compile_next_episode` while a stream is still running must
    be a no-op — otherwise we'd open two concurrent author calls and two
    deque-feeding tasks for the same episode."""
    starts = {"n": 0}
    proceed = asyncio.Event()

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        starts["n"] += 1
        async def _agen():
            yield _stream_scene("claim")
            await proceed.wait()  # hold the stream open
            yield Verdict(score=1, line="x")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    await loop._next_episode_scene()  # ack
    await loop._next_episode_scene()  # scene 1 — stream is now in flight
    assert starts["n"] == 1

    # Force a second compile attempt directly (the loop's normal path goes
    # through `_next_episode_scene`'s wait-for-scene-event, which would NOT
    # call compile again because the stream is active — but a defensive
    # compile must also be a no-op).
    await loop._compile_next_episode()
    assert starts["n"] == 1  # no second stream started

    proceed.set()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task


@pytest.mark.asyncio
async def test_streaming_cancellation_propagates_into_producer_generator() -> None:
    """Stream-task cancellation MUST raise CancelledError inside the
    producer's async generator — that's what triggers the underlying
    Anthropic `messages.stream` context manager's `__aexit__` and closes
    the SSE connection. Without this, we'd leak a long-lived HTTP stream
    every time URL divergence cancels an episode."""
    cancelled_inside_generator = asyncio.Event()

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("first")
            try:
                # Block — simulate the LLM mid-authoring scene 2.
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled_inside_generator.set()
                raise
            yield _stream_scene("never")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    first = await loop._next_episode_scene()
    assert first is not None and first.plan.title == "first"

    # Force divergence — should cancel the stream task.
    loop._safe_visible_url = lambda: "https://github.com/other/place"
    await loop._next_episode_scene()  # detects divergence, cancels

    # Give the cancellation a moment to propagate through the generator.
    if loop._episode_stream_task is not None:
        try:
            await asyncio.wait_for(loop._episode_stream_task, timeout=1.0)
        except (asyncio.CancelledError, Exception):
            pass

    assert cancelled_inside_generator.is_set(), (
        "CancelledError did NOT reach the producer's async generator. "
        "Without this propagation, the Anthropic messages.stream HTTP "
        "connection would leak on URL divergence."
    )


@pytest.mark.asyncio
async def test_next_episode_scene_returns_none_when_stream_stalls_between_scenes() -> None:
    """When the producer stalls (no scene for `_episode_stream_scene_wait_sec`),
    `_next_episode_scene` returns None so the loop can fall back to reactive
    instead of hanging the show. The stream task stays alive in the
    background — the next call picks up whatever it produced later."""
    started = asyncio.Event()
    unblock = asyncio.Event()

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("first")
            started.set()
            await unblock.wait()  # stall until the test releases us
            yield _stream_scene("second")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    # The helper sets scene_wait_sec=0.2 so this test is sub-second.
    first = await loop._next_episode_scene()
    assert first is not None and first.plan.title == "first"
    await started.wait()

    # Stream is stalled. The wait should time out and return None.
    t0 = asyncio.get_event_loop().time()
    result = await loop._next_episode_scene()
    elapsed = asyncio.get_event_loop().time() - t0
    assert result is None
    # The wait should have lasted approximately scene_wait_sec, not 12s.
    assert 0.15 <= elapsed <= 1.0, f"stall wait took {elapsed:.2f}s — should be ~0.2s"

    # Stream task still running — let it finish.
    unblock.set()
    if loop._episode_stream_task is not None:
        try:
            await asyncio.wait_for(loop._episode_stream_task, timeout=1.0)
        except (asyncio.CancelledError, Exception):
            pass


@pytest.mark.asyncio
async def test_streaming_seed_first_scene_timeout_clears_episode_state() -> None:
    """For a seed episode (no nav_plan), `_compile_next_episode_streaming`
    waits for the first scene. If that wait times out (stream never produces
    anything), the task is cancelled AND `_episode_repo_url` is cleared
    so subsequent compiles can try again."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            # Stall longer than the first-scene-wait timeout (1.0s in tests).
            await asyncio.sleep(10)
            yield _stream_scene("never")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")

    t0 = asyncio.get_event_loop().time()
    result = await loop._next_episode_scene()
    elapsed = asyncio.get_event_loop().time() - t0
    assert result is None
    # Should have timed out around first_scene_wait_sec (1.0s), not 60s.
    assert 0.9 <= elapsed <= 2.5, f"first-scene wait took {elapsed:.2f}s — should be ~1.0s"
    # State cleared so the next compile attempt isn't gated on the stale URL.
    assert loop._episode_repo_url == ""
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_streaming_chat_episode_marks_fired_exactly_once_across_multiple_scenes() -> None:
    """mark_fired fires inside the stream task's first-scene branch (gated
    by an asyncio.Event check). Subsequent scenes MUST NOT re-trigger it —
    otherwise the chat row gets re-marked on every scene, polluting the
    queue's lifecycle logs."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("install")
            yield _stream_scene("verdict")
            yield Verdict(score=42, line="x")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    await loop._next_episode_scene()  # ack
    # Let the stream task drain.
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    # Pop the rest sequentially — mark_fired ALREADY happened on first scene
    # arrival inside the stream task, BEFORE these pops.
    for _ in range(3):
        await loop._next_episode_scene()

    assert loop._chat_queue.fired == [7], (
        f"mark_fired was called {len(loop._chat_queue.fired)} times — must be exactly 1"
    )


@pytest.mark.asyncio
async def test_streaming_logs_time_to_first_scene_metric(caplog) -> None:
    """The streaming path's reason to exist is "scene 1 ready faster." The
    `episode_stream_first_scene` log must fire with a measured
    `first_scene_sec`, and `episode_stream_done` must close with both
    `first_scene_sec` AND `total_elapsed_sec`. Regression test: if anyone
    refactors away the timing instrumentation, this catches it before live."""
    import logging

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("verdict")
            yield Verdict(score=20, line="x")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    with caplog.at_level(logging.INFO, logger="showrunner.autonomous_loop"):
        await loop._next_episode_scene()
        # Drain
        if loop._episode_stream_task is not None:
            await loop._episode_stream_task

    msgs = " | ".join(r.getMessage() for r in caplog.records)
    # Stream open event fires before any scene
    assert "episode_stream_opened" in msgs
    # First-scene timing event fires once
    assert "episode_stream_first_scene " in msgs and "first_scene_sec=" in msgs
    # Per-scene-arrival fires per scene (2 roast scenes)
    arrival_count = sum(1 for r in caplog.records if "episode_stream_scene_arrived" in r.getMessage())
    assert arrival_count == 2, f"expected 2 scene_arrived logs, got {arrival_count}"
    # Verdict-arrived event fires
    assert "episode_stream_verdict_arrived" in msgs
    # Stream done event includes both timing fields
    done_msgs = [r.getMessage() for r in caplog.records if "episode_stream_done" in r.getMessage()]
    assert len(done_msgs) == 1
    assert "first_scene_sec=" in done_msgs[0]
    assert "total_elapsed_sec=" in done_msgs[0]


# ─── Plan 6: cross-episode memory (ShowLedger) ─────────────────────────


class _MultiHeadChatQueue:
    """A chat queue that yields a SEQUENCE of heads (one per peek_head),
    popping on mark_fired. Used to drive multi-episode tests where each
    episode pulls a different chat repo."""

    def __init__(self, heads: list[ChatRequest]) -> None:
        self._heads = list(heads)
        self.fired: list[int] = []
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self) -> ChatRequest | None:
        return self._heads[0] if self._heads else None

    def peek_at(self, offset: int) -> ChatRequest | None:
        return self._heads[offset] if 0 <= offset < len(self._heads) else None

    def mark_fired(self, rid: int) -> None:
        self.fired.append(rid)
        if self._heads:
            self._heads.pop(0)

    def mark_skipped(self, rid: int, reason: str) -> None:
        self.skipped.append((rid, reason))
        if self._heads:
            self._heads.pop(0)


@pytest.mark.asyncio
async def test_memory_threads_into_producer_and_summary_recorded_oneshot() -> None:
    """Plan 6: across TWO chat episodes, the second producer call's
    `memory=` includes a rendered summary of the first episode."""
    seen_memory: list[str] = []

    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        seen_memory.append(memory)
        title = "react" if "react" in url else "vue"
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(
                score=(72 if title == "react" else 31),
                line=f"{title} verdict.",
            ),
            repo_url=url,
        )

    loop = _seeding_loop(producer=producer)
    loop._chat_queue = _MultiHeadChatQueue([
        _chat_req(repo="facebook/react", user="kev", rid=1),
        _chat_req(repo="vuejs/vue", user="sam", rid=2),
    ])

    # Episode 1 (react): drain its 3 scenes (ack + claim + verdict).
    for _ in range(3):
        await loop._next_episode_scene()
    # Episode 2 (vue): first call triggers compile #2.
    await loop._next_episode_scene()

    # Episode 1 carries NO prior-episode memory (the cross-episode avoid-block
    # seed may be present, but no roasted repo); episode 2's memory mentions
    # react + score (2026-06-01: memory now = ledger.render() + avoid block).
    assert "facebook/react" not in seen_memory[0]
    assert "Repos already roasted" not in seen_memory[0]
    assert "facebook/react" in seen_memory[1]
    assert "72" in seen_memory[1]
    assert "kev" in seen_memory[1]  # submitter threaded into rendered memory
    assert loop._chat_queue.fired == [1, 2]


# ─── Plan 7: durable verdict persistence on verdict-scene serve ────


class _FakeVerdictStore:
    """Just enough to assert what gets persisted. Mirrors VerdictStore's
    `record(*, repo, score, verdict_line, submitter)` signature so the
    wiring exercises the real call shape."""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, *, repo, score, verdict_line="", submitter=None, **_):
        self.records.append({
            "repo": repo,
            "score": score,
            "verdict_line": verdict_line,
            "submitter": submitter,
        })
        return True


def _completed_loop_with_store(
    *, repo_url: str, score: int, line: str, submitter: str | None,
) -> "AutonomousLoop":
    """Minimal AutonomousLoop pre-populated for `_mark_completed` calls.

    Lifecycle revised 2026-05-28: persist fires on COMPLETION, not on
    serve. So tests construct a loop with the episode state already
    populated (as if the verdict scene had just been pushed) and then
    call `_mark_completed` with a `_PushedScene(title="verdict", …)`.
    Live measurement showed serve-time persist fired the leaderboard
    reveal ~45s BEFORE the avatar actually spoke the score; mark-
    completed fires within 0-3s of the spoken score."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._emit_debug = lambda *_a, **_kw: None
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_repo_url = repo_url
    loop._episode_submitter = submitter
    loop._episode_verdict = Verdict(score=score, line=line)
    loop._verdict_store = _FakeVerdictStore()
    loop._episode_verdict_persisted = False
    return loop


def _verdict_pushed_scene(*, repo_url: str) -> "object":
    """A `_PushedScene` with title='verdict' and projected_url=repo_url
    so `_mark_completed` runs the persist path."""
    from showrunner.autonomous_loop import _PushedScene
    return _PushedScene(
        segment_id="seg-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        spoken_text="…",
        estimated_speech_sec=20.0,
        projected_url=repo_url,
    )


def test_verdict_persisted_when_verdict_scene_completes() -> None:
    """The leaderboard row is written when the verdict-titled scene's
    `_mark_completed` fires — NOT when it was served. Verifies the
    2026-05-28 fix that aligns the leaderboard reveal with the spoken
    score instead of 45s ahead of it."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=33, line="Needs receipts.", submitter="alex",
    )
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))

    assert len(loop._verdict_store.records) == 1
    rec = loop._verdict_store.records[0]
    assert rec["repo"] == "foo/bar"
    assert rec["score"] == 33
    assert rec["verdict_line"] == "Needs receipts."
    assert rec["submitter"] == "alex"
    assert loop._episode_verdict_persisted is True


def test_verdict_NOT_persisted_when_verdict_scene_never_completes() -> None:
    """The whole point of moving persist to `_mark_completed`: if URL
    divergence drops the verdict scene BEFORE completion, no row is
    written. Pre-fix this leaked a row for a verdict the audience
    never heard (serve-time persist fired even when the scene was
    later dropped from the deque)."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=33, line="x", submitter=None,
    )
    # Simulate cut-short: claim scene completes, then divergence clears
    # the deque before the verdict scene reaches _mark_completed.
    from showrunner.autonomous_loop import _PushedScene
    claim_pushed = _PushedScene(
        segment_id="seg-claim", target_actions=0, pushed_at=0.0,
        title="claim", used_fallback=False, spoken_text="…",
        estimated_speech_sec=20.0,
        projected_url="https://github.com/foo/bar",
    )
    loop._mark_completed(claim_pushed)
    # No verdict completion → no record written.
    assert loop._verdict_store.records == []
    assert loop._episode_verdict_persisted is False


def test_verdict_not_persisted_when_no_store_wired() -> None:
    """Reactive-only runs construct AutonomousLoop without a store. The
    persist path must skip silently when `_verdict_store is None`."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=10, line="x", submitter=None,
    )
    loop._verdict_store = None  # simulate no store wired

    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    # No crash, no implicit record-keeping anywhere — silent skip.


def test_verdict_persists_only_once_per_episode_via_flag() -> None:
    """If `_persist_episode_verdict` is invoked twice (defensive — e.g.
    a future code path also calls it, or two cues complete the same
    verdict scene), only ONE record lands. Pins the idempotency flag."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=50, line="Y", submitter=None,
    )
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    # Direct double-invocation of the helper:
    loop._persist_episode_verdict()
    loop._persist_episode_verdict()
    assert len(loop._verdict_store.records) == 1


def test_only_verdict_titled_scene_completion_persists() -> None:
    """A non-verdict scene's `_mark_completed` MUST NOT trigger persist.
    Pin the title-gate so a future refactor doesn't accidentally fire
    persist on claim/install/etc. completions."""
    from showrunner.autonomous_loop import _PushedScene
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=77, line="Solid.", submitter=None,
    )
    for title in ("claim", "install", "examples", "demo", "activity"):
        pushed = _PushedScene(
            segment_id=f"seg-{title}", target_actions=0, pushed_at=0.0,
            title=title, used_fallback=False, spoken_text="…",
            estimated_speech_sec=20.0,
            projected_url="https://github.com/foo/bar",
        )
        loop._mark_completed(pushed)
    assert loop._verdict_store.records == []  # nothing persisted yet
    assert loop._episode_verdict_persisted is False

    # Now complete the verdict scene → persist fires.
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    assert len(loop._verdict_store.records) == 1
    assert loop._verdict_store.records[0]["score"] == 77


# ─── 2026-05-29: verdict persist uses scene snapshot (race fix) ─────────


def test_verdict_persist_uses_scene_snapshot_when_loop_state_has_moved_on() -> None:
    """Regression for live run 2026-05-28: ruff verdict scene's
    on-screen cues fire ~30-60s after push (HeyGen buffer drain). In
    that window the loop already started compile-ahead for the NEXT
    episode (crawl4ai) and reset `_episode_verdict` to None + then
    set it to crawl4ai's score. When ruff's verdict scene_completed
    fired, persist used the GLOBAL loop state (crawl4ai's score) and
    wrote crawl4ai's score under crawl4ai's repo — losing ruff's 82.

    Fix: the pushed scene carries an `episode_verdict_snapshot`
    captured at push time. Persist uses the snapshot, not the global
    state. Verifies that with a snapshot pointing at ruff, the persist
    writes ruff's score even though the loop's current state is now
    crawl4ai."""
    from showrunner.autonomous_loop import _PushedScene
    loop = _completed_loop_with_store(
        repo_url="https://github.com/unclecode/crawl4ai",  # ← loop has MOVED ON to crawl4ai
        score=48, line="48 of 100.", submitter=None,
    )
    # Pushed scene captured ruff's state at push time.
    pushed = _PushedScene(
        segment_id="seg-ruff-verdict",
        target_actions=0, pushed_at=0.0, title="verdict",
        used_fallback=False, spoken_text="...", estimated_speech_sec=20.0,
        projected_url="https://github.com/astral-sh/ruff",
        episode_verdict_snapshot=Verdict(score=82, line="82 out of 100."),
        episode_repo_url_snapshot="https://github.com/astral-sh/ruff",
        episode_submitter_snapshot=None,
    )
    loop._mark_completed(pushed)

    assert len(loop._verdict_store.records) == 1
    rec = loop._verdict_store.records[0]
    assert rec["repo"] == "astral-sh/ruff", (
        f"persist used global state instead of snapshot; record: {rec}"
    )
    assert rec["score"] == 82
    assert rec["verdict_line"] == "82 out of 100."


def test_verdict_persist_idempotent_per_segment_id() -> None:
    """Each verdict scene's segment_id is recorded after persist so a
    redundant scene_completed for the same segment doesn't double-write.
    The per-episode flag remains for legacy callers (snapshot=None)."""
    from showrunner.autonomous_loop import _PushedScene
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=50, line="x", submitter=None,
    )
    # Initialize the per-segment set so the production code path runs.
    loop._persisted_verdict_segment_ids = set()
    pushed = _PushedScene(
        segment_id="seg-once",
        target_actions=0, pushed_at=0.0, title="verdict",
        used_fallback=False, spoken_text="...", estimated_speech_sec=20.0,
        projected_url="https://github.com/foo/bar",
        episode_verdict_snapshot=Verdict(score=50, line="x"),
        episode_repo_url_snapshot="https://github.com/foo/bar",
        episode_submitter_snapshot=None,
    )
    loop._mark_completed(pushed)
    loop._mark_completed(pushed)  # second call must be a no-op
    assert len(loop._verdict_store.records) == 1


@pytest.mark.asyncio
async def test_ledger_records_repo_score_and_submitter_oneshot() -> None:
    """Plan 6: a single chat episode records an EpisodeSummary with the
    repo slug, verdict score, verdict line, beats, and submitter."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(score=44, line="Mid."),
            repo_url=url,
        )

    loop = _seeding_loop(
        chat_head=_chat_req(repo="foo/bar", user="alex", rid=9),
        producer=producer,
    )
    await loop._next_episode_scene()  # compiles episode 1

    recent = loop._show_ledger.recent(5)
    assert len(recent) == 1
    s = recent[0]
    assert s.repo == "foo/bar"
    assert s.score == 44
    assert s.verdict_line == "Mid."
    assert s.submitter == "alex"
    assert "claim" in s.beats and "verdict" in s.beats


@pytest.mark.asyncio
async def test_ledger_skips_record_on_empty_producer_oneshot() -> None:
    """If the producer returns no scenes, the loop should NOT record an
    EpisodeSummary (nothing meaningful happened)."""
    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        return ProducedEpisode(
            segments=[], verdict=Verdict(score=0, line="x"), repo_url=url,
        )

    loop = _seeding_loop(chat_head=_chat_req(rid=1), producer=producer)
    await loop._next_episode_scene()

    assert loop._show_ledger.recent(5) == []


# ─── Plan 6: same memory wiring on the STREAMING path ──────────────────


@pytest.mark.asyncio
async def test_streaming_memory_threads_into_producer_and_summary_recorded() -> None:
    """Plan 6 streaming: across two chat-driven streaming episodes, the
    second producer's `memory=` includes a rendered summary of the first."""
    seen_memory: list[str] = []

    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        seen_memory.append(memory)
        title = "react" if "react" in url else "vue"
        score = 72 if title == "react" else 31

        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("verdict")
            yield Verdict(score=score, line=f"{title} verdict.")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream)
    loop._chat_queue = _MultiHeadChatQueue([
        _chat_req(repo="facebook/react", user="kev", rid=1),
        _chat_req(repo="vuejs/vue", user="sam", rid=2),
    ])

    # Episode 1: drain ack + 2 roast scenes, then wait for stream to finish.
    await loop._next_episode_scene()  # ack — triggers compile #1
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    while loop._episode_scenes:
        await loop._next_episode_scene()

    # Episode 2: pop next scene — triggers compile #2 with memory from #1.
    await loop._next_episode_scene()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    # First producer call carried no prior-episode memory; second saw the
    # react summary (2026-06-01: memory = ledger.render() + cross-episode
    # avoid block, so the seed block may be present but no roasted repo).
    assert "facebook/react" not in seen_memory[0]
    assert "Repos already roasted" not in seen_memory[0]
    assert len(seen_memory) >= 2
    assert "facebook/react" in seen_memory[1]
    assert "72" in seen_memory[1]
    assert "kev" in seen_memory[1]


@pytest.mark.asyncio
async def test_streaming_ledger_records_after_stream_completes() -> None:
    """Plan 6 streaming: after the stream finishes (Verdict yielded), the
    ledger has one EpisodeSummary with the right repo/score/beats/submitter."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("install")
            yield _stream_scene("verdict")
            yield Verdict(score=22, line="Buried install command.")
        return _agen()

    loop = _streaming_loop(
        chat_head=_chat_req(repo="alice/dotfiles", user="bob", rid=4),
        producer_stream=producer_stream,
    )
    await loop._next_episode_scene()  # ack — triggers compile
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    recent = loop._show_ledger.recent(5)
    assert len(recent) == 1
    s = recent[0]
    assert s.repo == "alice/dotfiles"
    assert s.score == 22
    assert s.verdict_line == "Buried install command."
    assert s.submitter == "bob"
    # All three streamed scene titles are in the beats list, in order.
    assert s.beats == ("claim", "install", "verdict")


@pytest.mark.asyncio
async def test_streaming_ledger_does_not_record_when_no_verdict() -> None:
    """Plan 6 streaming: a stream that fails before yielding a Verdict
    should NOT record a summary (an incomplete episode would mislead the
    next LLM call about what was actually covered)."""
    def producer_stream(url, *, memory="", chat_messages=None, submitter=None):
        async def _agen():
            yield _stream_scene("claim")
            # No Verdict — simulate stream cut off before reaching the end.
        return _agen()

    loop = _streaming_loop(
        chat_head=_chat_req(rid=5),
        producer_stream=producer_stream,
    )
    await loop._next_episode_scene()  # ack — triggers compile
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    assert loop._show_ledger.recent(5) == []


# ─── Plan §7+§8 Task 10: _EpisodeSource shape (types only) ─────────────

from showrunner.autonomous_loop import _EpisodeSource
from showrunner.episode_transitions import TransitionKind


def test_episode_source_has_transition_field_required() -> None:
    src = _EpisodeSource(
        transition=TransitionKind.DIRECT_ACK,
        url="https://github.com/owner/repo",
        submitter=None,
        chat_request_id=None,
        nav_scene=None,
    )
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.transition_scenes == ()
    assert src.collapsed_chat_request_ids == ()
    assert src.prior_summary is None
    assert src.bad_url is False


def test_episode_source_carries_callback_modifier_fields() -> None:
    from showrunner.show_ledger import EpisodeSummary as _ES
    from showrunner.episode_author import Scene as _Scene

    prepended = (_Scene(beat="callback", narration="ari we already did this.", cue_intents=()),)
    src = _EpisodeSource(
        transition=TransitionKind.GOOGLE_ACK,
        url="https://github.com/owner/repo",
        submitter="bryn",
        chat_request_id=42,
        nav_scene=None,
        transition_scenes=prepended,
        prior_summary=_ES(repo="owner/repo", score=28, verdict_line="x"),
        collapsed_chat_request_ids=(11, 12),
    )
    assert src.transition_scenes == prepended
    assert src.collapsed_chat_request_ids == (11, 12)
    assert src.prior_summary.repo == "owner/repo"


# ─── Plan §7+§8 Task 12: trending preflight ────────────────────────────

from showrunner.trending_map import TrendingEntry as _TEntry, TrendingMap as _TMap


def _preflight_loop(*, chat_empty: bool = True, seeded: bool = True,
                    autonomous: bool = True, has_preflight_executor: bool = True):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    class _Q:
        def peek_head(self): return None if chat_empty else "any"
        def peek_at(self, _o): return self.peek_head() if _o == 0 else None
    loop._chat_queue = _Q()
    loop._show_ledger = type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset(),
        "render": lambda self, n=4: "",
    })()
    loop._episode_seeded = seeded
    loop._autonomous_trending_on_empty = autonomous
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._preflight_executor = "exec" if has_preflight_executor else None
    import time as _t
    loop._clock = _t.monotonic
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_fires_when_all_conditions_met(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()

    async def fake_preflight():
        return _TMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is not None
    await loop._trending_preflight_task
    # After preflight ran, the map is cached (or None on failure).
    assert loop._pending_trending_map is not None  # empty map is still a "ran successfully" signal


def test_maybe_kick_trending_preflight_skips_when_chat_nonempty() -> None:
    loop = _preflight_loop(chat_empty=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_not_seeded() -> None:
    loop = _preflight_loop(seeded=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_disabled() -> None:
    loop = _preflight_loop(autonomous=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_already_cached() -> None:
    loop = _preflight_loop()
    loop._pending_trending_map = _TMap(entries=(), period="today")
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_without_preflight_executor() -> None:
    loop = _preflight_loop(has_preflight_executor=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_is_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()
    import asyncio as _aio
    started = _aio.Event()
    release = _aio.Event()
    call_count = {"n": 0}

    async def fake_preflight():
        call_count["n"] += 1
        started.set()
        await release.wait()
        return _TMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    await started.wait()
    loop._maybe_kick_trending_preflight()  # second call while first in flight
    release.set()
    await loop._trending_preflight_task
    assert call_count["n"] == 1


@pytest.mark.asyncio
async def test_resolve_trending_map_times_out_on_hung_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hung preflight (network/Playwright capture with no inner deadline) must
    NOT hang the compile-ahead forever — it times out, ERRORs (catchable), and
    returns None so the caller falls through to slop/standby. Verified soak
    2026-06-04: a silent hang here drip-fed 26 standby scenes over ~5 min,
    runway crashed to -147, and the operator killed the stream."""
    import asyncio as _aio
    from types import SimpleNamespace

    loop = _preflight_loop()
    loop._config = SimpleNamespace(trending_preflight_timeout_sec=0.05)
    loop._emit_debug = lambda *a, **k: None  # harness doesn't wire the event log

    started = _aio.Event()

    async def hung_preflight():
        started.set()
        await _aio.Event().wait()  # never resolves → simulates the silent hang

    monkeypatch.setattr(loop, "_preflight_trending", hung_preflight, raising=False)

    # Outer guard: if the internal timeout were broken this fails fast instead
    # of hanging the whole suite.
    result = await _aio.wait_for(loop._resolve_trending_map_or_timeout(), timeout=2.0)
    assert started.is_set()   # the preflight actually started...
    assert result is None     # ...then timed out and recovered to None (not a hang)


@pytest.mark.asyncio
async def test_resolve_trending_map_returns_map_when_preflight_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Healthy path: a fast preflight's map is returned unchanged (no timeout)."""
    from types import SimpleNamespace

    loop = _preflight_loop()
    loop._config = SimpleNamespace(trending_preflight_timeout_sec=5.0)
    loop._emit_debug = lambda *a, **k: None
    tmap = _TMap(entries=(), period="today")

    async def fast_preflight():
        return tmap

    monkeypatch.setattr(loop, "_preflight_trending", fast_preflight, raising=False)

    result = await loop._resolve_trending_map_or_timeout()
    assert result is tmap


@pytest.mark.asyncio
async def test_preflight_trending_filters_against_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preflight task filters trending entries against ShowLedger.recent_slugs."""
    loop = _preflight_loop()
    loop._show_ledger = type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset({"a/one"}),
        "render": lambda self, n=4: "",
    })()

    raw_map = _TMap(
        entries=(
            _TEntry(repo_slug="a/one", repo_url="x", headline_text="x", description="d",
                    selector="s", rank=1, language="Py"),
            _TEntry(repo_slug="b/two", repo_url="x", headline_text="x", description="d",
                    selector="s", rank=2, language="Py"),
        ),
        period="today",
    )

    from showrunner.episode_capture import TrendingBundle
    from showrunner.browser_director import PageSnapshot

    snap = PageSnapshot(
        url="https://github.com/trending", title="t",
        visible_text="", viewport_text="", viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=raw_map,
    )
    bundle = TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=raw_map)

    async def fake_capture(executor, period="today", language=None):
        return bundle

    monkeypatch.setattr("showrunner.autonomous_loop.capture_trending", fake_capture, raising=False)

    result = await loop._preflight_trending()
    # Daily board already yields a fresh entry (b/two), so the ladder
    # returns at "today" without consulting weekly/monthly.
    assert [e.repo_slug for e in result.entries] == ["b/two"]


# ─── Plan §7+§8 Task 13: compile-ahead trigger ─────────────────────────

import time as _time_mod


def _compile_ahead_loop(*, backlog_cap: int = 2):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, compile_ahead_backlog_cap=backlog_cap)
    loop._episode_stream_complete = True
    loop._episode_scenes = deque()
    loop._episode_stream_task = None
    loop._compile_ahead_task = None
    from unittest.mock import AsyncMock as _AM
    loop._episode_producer_stream = _AM()  # truthy
    loop._episode_producer = None
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_at_low_runway(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._compile_ahead_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_even_when_runway_is_high(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-05-29: compile-ahead used to be gated on `runway < 45s`,
    which delayed the next episode's authoring until the current
    episode's audio was mostly drained. Verified live: ruff streaming
    finished at 09:59:17 but hyperframes compile didn't fire until
    10:00:45 (1m 28s of LLM idle time). The gate is now dropped —
    compile-ahead fires AS SOON AS the LLM is free
    (`_episode_stream_complete = True`)."""
    loop = _compile_ahead_loop()
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    # High runway — under the OLD gate this would have skipped.
    loop._maybe_kick_compile_ahead(runway_sec=60.0)
    assert loop._compile_ahead_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_does_NOT_fire_with_full_deque(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for the 2026-05-31 runaway: with a backlog over the cap,
    compile-ahead must NOT author another episode (the old behavior let the
    deque grow 0→5→…→44 and the divergence guard yanked the browser to future
    repos). It must skip and log compile_ahead_skipped_backlog."""
    loop = _compile_ahead_loop(backlog_cap=2)
    for i in range(5):  # 5 > cap(2)
        loop._episode_scenes.append(f"scene-{i}")
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert loop._compile_ahead_task is None  # no task spawned
    assert called["n"] == 0  # did NOT author ahead
    # Deque untouched — no runaway growth.
    assert len(loop._episode_scenes) == 5


@pytest.mark.asyncio
async def test_zero_scene_compile_restores_prior_repo_so_divergence_cant_navigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compile that streams ZERO roast scenes (e.g. a non-repo trending pick
    like the 2026-05-31 social-auto-upload case) must be discarded: the global
    _episode_repo_url is restored to the PRIOR episode's repo so divergence
    recovery can't navigate to the repo that produced nothing."""
    prior_repo = "https://github.com/prior/aired"
    empty_repo = "https://github.com/empty/no-roast"

    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._episode_repo_url = prior_repo  # the episode that actually aired
    loop._episode_submitter = "earlier"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.DIRECT_ACK, url=empty_repo, submitter=None,
        chat_request_id=None, nav_scene=None,
    )

    async def empty_producer(url, *, memory="", chat_messages=None, submitter=None):
        return
        yield  # pragma: no cover - makes this an async generator that yields nothing

    loop._episode_producer_stream = empty_producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    # Zero scenes streamed → compile discarded → global restored to the prior
    # (aired) repo, NOT left pointing at the empty repo.
    assert loop._episode_repo_url == prior_repo
    assert loop._episode_submitter == "earlier"


@pytest.mark.asyncio
async def test_zero_scene_trending_pick_removes_queued_browse_pick_for_failed_repo(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """The REAL 2026-05-31 case: a TRENDING_BROWSE pick whose repo yields ZERO
    roast scenes (non-repo page). The browse+pick transition scenes are queued
    BEFORE the producer proves the repo is real, so restoring the global alone
    isn't enough — the still-queued browse/pick (bound to the dud repo) would
    still navigate/click into it. They (and their ctx) must be removed."""
    from showrunner.episode_author import Scene as _Scene
    from showrunner.trending_map import TrendingEntry, TrendingMap

    prior_repo = "https://github.com/prior/aired"
    bad_repo = "https://github.com/bad/notrepo"

    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._episode_repo_url = prior_repo
    loop._preflight_executor = "exec"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    # Non-empty filtered map so the branch proceeds to produce_trending_pick.
    entry = TrendingEntry(
        repo_slug="bad/notrepo", repo_url=bad_repo, headline_text="bad / notrepo",
        description="a profile page, not a repo", selector='css=a[href$="/bad/notrepo"]',
        rank=1, language="Python",
    )
    loop._pending_trending_map = TrendingMap(entries=(entry,), period="today")

    browse_scene = _Scene(beat="browse", narration="Let's check out the board.", cue_intents=())
    pick_scene = _Scene(beat="pick", narration="Picking bad/notrepo.", cue_intents=())

    import logging as _logging

    async def fake_pick(executor, client, memory, chat_messages=None, trending_map=None, prior_summary=None):
        return entry, browse_scene, pick_scene, trending_map

    async def empty_producer(url, *, memory="", chat_messages=None, submitter=None):
        return
        yield  # pragma: no cover - empty async generator

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)
    loop._episode_producer_stream = empty_producer

    with caplog.at_level(_logging.INFO, logger="showrunner.autonomous_loop"):
        await loop._compile_next_episode_streaming()
        if loop._episode_stream_task is not None:
            await loop._episode_stream_task

    # The discard log proves the browse/pick were queued THEN removed (not just
    # never added): browse + pick = 2 still-unpushed scenes dropped.
    discard = [r.getMessage() for r in caplog.records if "episode_zero_scene_discarded" in r.getMessage()]
    assert discard, "expected an episode_zero_scene_discarded log"
    assert "dropped_scenes=2" in discard[-1]

    # Global restored AND the dud repo's browse/pick scenes + their ctx removed,
    # so divergence recovery can't navigate to the failed repo.
    assert loop._episode_repo_url == prior_repo
    assert list(loop._episode_scenes) == []
    assert loop._scene_episode_ctx == {}


@pytest.mark.asyncio
async def test_zero_scene_cleanup_clears_failed_scene_already_in_planner_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planner-slot edition of the zero-scene cleanup: a failed browse scene
    that's already been popped from the deque into `_planned_slot` (pre-push)
    must ALSO be discarded — the deque rebuild alone misses it, leaving the
    slot + ctx pointing at the dud repo."""
    import asyncio as _aio
    from showrunner.episode_author import Scene as _Scene
    from showrunner.trending_map import TrendingEntry, TrendingMap

    prior_repo = "https://github.com/prior/aired"
    bad_repo = "https://github.com/bad/notrepo"

    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._episode_repo_url = prior_repo
    loop._preflight_executor = "exec"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    # Planner-slot machinery (the streaming helper doesn't set it).
    loop._slot_lock = _aio.Lock()
    loop._plan_ready = _aio.Event()
    loop._slot_empty = _aio.Event()
    loop._planned_slot = None
    # Large first-scene wait so the compile doesn't timeout-cancel before we
    # pop the browse into the slot.
    loop._episode_stream_first_scene_wait_sec = 5.0
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    entry = TrendingEntry(
        repo_slug="bad/notrepo", repo_url=bad_repo, headline_text="bad / notrepo",
        description="a profile page", selector='css=a[href$="/bad/notrepo"]',
        rank=1, language="Python",
    )
    loop._pending_trending_map = TrendingMap(entries=(entry,), period="today")
    browse_scene = _Scene(beat="browse", narration="board.", cue_intents=())
    pick_scene = _Scene(beat="pick", narration="pick bad.", cue_intents=())

    async def fake_pick(executor, client, memory, chat_messages=None, trending_map=None, prior_summary=None):
        return entry, browse_scene, pick_scene, trending_map

    release = _aio.Event()

    async def gated_empty_producer(url, *, memory="", chat_messages=None, submitter=None):
        await release.wait()
        return
        yield  # pragma: no cover - empty async generator

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)
    loop._episode_producer_stream = gated_empty_producer

    # Run compile as a task; it queues browse+pick, starts the (gated) runner,
    # and parks on the first-scene wait.
    compile_task = _aio.create_task(loop._compile_next_episode_streaming())
    await _aio.sleep(0.05)
    titles = [s.title for s in loop._episode_scenes]
    assert "browse" in titles and "pick" in titles

    # Emulate the planner worker: pop browse out of the deque into the slot.
    browse_seg = loop._episode_scenes.popleft()
    assert browse_seg.title == "browse"
    loop._planned_slot = loop._wrap_episode_scene(browse_seg)
    assert id(loop._planned_slot.plan) in loop._scene_episode_ctx  # ctx still present

    # Producer yields zero scenes → runner finishes → discard cleanup.
    release.set()
    await compile_task

    # Slot cleared, deque empty, ALL failed-repo ctx gone, global restored.
    assert loop._planned_slot is None
    assert list(loop._episode_scenes) == []
    assert loop._scene_episode_ctx == {}
    assert loop._episode_repo_url == prior_repo


def _push_loop():
    """Minimal loop for exercising _push_committed_segment in isolation."""
    import asyncio as _aio
    from types import SimpleNamespace
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._stop_event = _aio.Event()
    loop._config = SimpleNamespace(push_poll_interval_sec=0.01)
    loop._force_next_push = False
    loop._browser_failures = []
    loop._record_browser_failure = lambda sid, reason: loop._browser_failures.append(reason)
    loop._maybe_stop_on_browser_failures = lambda: None
    return loop


@pytest.mark.asyncio
async def test_player_clock_not_ready_retries_same_segment_no_browser_failure() -> None:
    """Fix 2: 'player clock not ready' is a TRANSIENT deferral — retry the SAME
    committed segment until it pushes, never record a browser failure or
    release the slot (which produced the standby storm)."""
    from showrunner.runtime import PushResult
    loop = _push_loop()

    class _FlipRuntime:
        def __init__(self, fail_polls):
            self.calls = 0
            self.fail_polls = fail_polls
            self.discarded = []

        async def push_next_if_needed(self, *, force=False):
            self.calls += 1
            if self.calls <= self.fail_polls:
                return PushResult(pushed=False, reason="player clock not ready", runway_sec=10.0)
            return PushResult(pushed=True, reason="ok", runway_sec=10.0)

        def discard_committed(self, sid):
            self.discarded.append(sid)
            return 0

    loop._runtime = _FlipRuntime(fail_polls=3)
    push = await loop._push_committed_segment("seg-1")

    assert push is not None and push.pushed is True   # eventually pushed
    assert loop._runtime.calls == 4                    # 3 deferrals + 1 success, SAME segment
    assert loop._browser_failures == []                # no browser failure recorded
    assert loop._runtime.discarded == []               # not discarded (deferral, not rejection)


@pytest.mark.asyncio
async def test_non_deferral_push_rejection_rolls_back_committed_segment() -> None:
    """Fix 4: a genuine (non-deferral) push rejection rolls the committed
    segment back out of the CommitQueue by id so it can't leak."""
    from showrunner.runtime import PushResult
    loop = _push_loop()

    class _RejectRuntime:
        def __init__(self):
            self.discarded = []

        async def push_next_if_needed(self, *, force=False):
            return PushResult(pushed=False, reason="producer rejected: 400 bad request", runway_sec=10.0)

        def discard_committed(self, sid):
            self.discarded.append(sid)
            return 1

    loop._runtime = _RejectRuntime()
    push = await loop._push_committed_segment("seg-X")

    assert push is not None and push.pushed is False
    assert loop._runtime.discarded == ["seg-X"]        # rolled back
    assert loop._browser_failures == ["push not accepted: producer rejected: 400 bad request"]


@pytest.mark.asyncio
async def test_hard_cap_reject_does_not_tight_loop() -> None:
    """Fix 5: a persistently-rejecting accept_plan (committed-queue hard cap)
    must back off, not spin thousands of accept→reject cycles per second (the
    storm did 14,728 in ~51s)."""
    import asyncio as _aio
    import time as _t
    from types import SimpleNamespace
    from showrunner.segment_plan import SegmentPlan

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._stop_event = _aio.Event()
    loop._plan_ready = _aio.Event()
    loop._slot_empty = _aio.Event()
    loop._slot_lock = _aio.Lock()
    loop._scene_episode_ctx = {}
    loop._last_push_at = 0.0
    loop._clock = _t.monotonic
    loop._config = SimpleNamespace(
        push_poll_interval_sec=0.05, min_inter_push_sec=0.0, actions_poll_interval_sec=0.01,
        max_scenes=None,
    )
    loop._max_scene_goal_reached = lambda: False
    loop._scene_push_budget_exhausted = lambda: False
    loop._next_segment_id = lambda: "seg"
    loop._record_planner_failure = lambda *a, **k: None
    loop._state = SimpleNamespace(last_segment_id="")

    async def _runway_ok():
        return True
    loop._wait_until_runway_low = _runway_ok

    plan = SegmentPlan(title="standby", narration="x", cues=(), source="standby")
    calls = {"n": 0}

    class _HardCapRuntime:
        def accept_plan(self, plan_arg, *, segment_id, **_kw):
            calls["n"] += 1
            # Re-arm the slot so the pusher keeps looping (simulates planner).
            loop._planned_slot = SimpleNamespace(plan=plan, used_fallback=False, fallback_reason=None)
            loop._plan_ready.set()
            return SimpleNamespace(accepted=False, reason="committed queue hard cap would be exceeded")
    loop._runtime = _HardCapRuntime()

    loop._planned_slot = SimpleNamespace(plan=plan, used_fallback=False, fallback_reason=None)
    loop._plan_ready.set()

    task = _aio.create_task(loop._pusher_worker())
    await _aio.sleep(0.25)
    loop._stop_event.set()
    loop._plan_ready.set()  # unblock the final wait
    await task

    # ~0.25s / 0.05s backoff ≈ 5 rejects. Without backoff it'd be thousands.
    assert calls["n"] <= 8, f"tight loop: {calls['n']} rejects in 0.25s"
    assert calls["n"] >= 1


@pytest.mark.asyncio
async def test_trending_missing_cache_runs_preflight_not_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fix 1: `_pending_trending_map is None` (no preflight cached yet, e.g. at
    boot after the seed was skipped) must RUN the preflight and author, not
    standby. The 00:39 storm standby'd immediately and never authored."""
    from showrunner.episode_author import Scene as _Scene, Verdict
    from showrunner.trending_map import TrendingEntry, TrendingMap

    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._preflight_executor = "exec"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    loop._pending_trending_map = None        # MISSING cache (not exhaustion)
    loop._trending_preflight_task = None
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    entry = TrendingEntry(
        repo_slug="fresh/repo", repo_url="https://github.com/fresh/repo", headline_text="fresh",
        description="d", selector='css=a[href$="/fresh/repo"]', rank=1, language="Python",
    )
    preflight_calls = {"n": 0}

    async def fake_preflight():
        preflight_calls["n"] += 1
        return TrendingMap(entries=(entry,), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    browse = _Scene(beat="browse", narration="b", cue_intents=())
    pick = _Scene(beat="pick", narration="p", cue_intents=())

    async def fake_pick(executor, client, memory, chat_messages=None, trending_map=None, prior_summary=None):
        return entry, browse, pick, trending_map

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    async def producer(url, *, memory="", chat_messages=None, submitter=None):
        yield SegmentPlan(title="claim", narration="roast.", cues=(), source="episode")
        yield Verdict(score=50, line="50/100.")

    loop._episode_producer_stream = producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    titles = [s.title for s in loop._episode_scenes]
    assert preflight_calls["n"] == 1          # ran the preflight on missing cache
    assert "browse" in titles and "pick" in titles  # authored a real episode
    assert "standby" not in titles            # did NOT standby


@pytest.mark.asyncio
async def test_trending_missing_cache_empty_preflight_does_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    """Counterpart: when the preflight RAN and returned an empty map (real
    exhaustion), standby is correct."""
    from showrunner.trending_map import TrendingMap

    loop = _streaming_loop()
    loop._scene_episode_ctx = {}
    loop._preflight_executor = "exec"
    loop._publish_now_roasting = lambda: None
    loop._emit_debug = lambda *a, **k: None
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )

    async def fake_preflight_empty():
        return TrendingMap(entries=(), period="monthly")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight_empty, raising=False)

    pick_calls = {"n": 0}

    async def fake_pick(*a, **k):
        pick_calls["n"] += 1
        return None

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()

    assert pick_calls["n"] == 0  # never reached the pick — real exhaustion
    assert [s.title for s in loop._episode_scenes] == ["standby"]


@pytest.mark.asyncio
async def test_divergence_does_not_navigate_to_future_repo_while_old_scenes_queued() -> None:
    """Wrong-repo regression (2026-05-31): compile-ahead set the GLOBAL
    _episode_repo_url to a FUTURE repo, but the scene about to play belongs to
    the OLD repo the browser is still on. _next_episode_scene must NOT navigate
    the visible browser forward to the future repo — it serves the old scene in
    place."""
    import time as _t
    from types import SimpleNamespace
    from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig, _EpisodeCtx
    from showrunner.segment_plan import SegmentPlan

    old_repo = "https://github.com/old/current"
    future_repo = "https://github.com/future/compiled-ahead"

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True)
    old_scene = SegmentPlan(title="claim", narration="Old episode scene.", cues=(), source="episode")
    loop._episode_scenes = deque([old_scene])
    loop._scene_episode_ctx = {id(old_scene): _EpisodeCtx(repo_url=old_repo, submitter=None)}
    loop._episode_stream_task = None
    loop._compile_ahead_task = None
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    # Compile-ahead already moved the GLOBAL to the future repo...
    loop._episode_repo_url = future_repo
    # ...but the browser is still on the OLD repo (what's actually playing).
    loop._safe_visible_url = lambda: old_repo
    loop._clock = _t.monotonic
    loop._emit_debug = lambda *a, **k: None

    class _FakeExec:
        def __init__(self):
            self.navigations = []

        async def execute(self, cue):
            if getattr(cue, "op", "") == "navigate":
                self.navigations.append(cue.target)
    loop._executor = _FakeExec()

    result = await loop._next_episode_scene()

    # Served the OLD scene in place — did NOT yank the browser forward.
    assert result is not None and result.plan is old_scene
    assert loop._executor.navigations == []  # no navigate to the future repo
    assert loop._episode_repo_url == future_repo  # globals untouched, deque not dropped
    assert len(loop._episode_scenes) == 0  # the one old scene was served


@pytest.mark.asyncio
async def test_cold_open_served_first_and_kicks_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 2: at boot (nothing queued/in-flight/streaming), the first
    _next_episode_scene serves a deterministic cold-open AND kicks the real
    episode compile in the background — so the first push isn't gated on ~30s
    of authoring. One-time: a second call does not cold-open again."""
    from unittest.mock import AsyncMock as _AM
    loop = _streaming_loop()
    loop._cold_open_done = False        # simulate boot
    loop._scene_episode_ctx = {}
    loop._episode_scenes.clear()
    loop._episode_stream_task = None
    loop._compile_ahead_task = None
    loop._in_flight = {}
    loop._episode_stream_complete = True
    loop._episode_producer_stream = _AM()  # truthy so compile-ahead can kick
    loop._emit_debug = lambda *a, **k: None

    compiled = {"n": 0}

    async def fake_compile():
        compiled["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)

    result = await loop._next_episode_scene()
    assert result is not None and result.plan.title == "cold_open"
    assert loop._cold_open_done is True
    assert loop._compile_ahead_task is not None      # real episode authoring kicked
    await loop._compile_ahead_task
    assert compiled["n"] == 1

    # Second call must NOT cold-open again.
    loop._episode_scenes.clear()
    loop._compile_ahead_task = None

    async def _noop_compile():
        return None

    monkeypatch.setattr(loop, "_compile_next_episode", _noop_compile, raising=False)
    result2 = await loop._next_episode_scene()
    assert result2 is None or getattr(result2.plan, "title", "") != "cold_open"


def test_cold_open_narration_drawn_from_pool() -> None:
    """2026-06-04: the cold-open was a single fixed string that fired verbatim
    every run (the #1 most-repeated line in the corpus, and it opened with the
    banned 'Welcome back'). It's now a pool; the enqueued narration must be a
    member of _COLD_OPEN_LINES, the title stays 'cold_open', and no entry may
    use a SHOW_VOICE-banned opener."""
    from showrunner.autonomous_loop import _COLD_OPEN_LINES
    loop = _streaming_loop()
    enqueued: list = []
    loop._episode_append = lambda plan, ctx: enqueued.append(plan)
    loop._emit_debug = lambda *a, **k: None
    loop._enqueue_cold_open_scene()
    assert len(enqueued) == 1
    plan = enqueued[0]
    assert plan.title == "cold_open"
    assert plan.narration in _COLD_OPEN_LINES
    # No banned AI-tell openers leaked into the pool.
    for line in _COLD_OPEN_LINES:
        low = line.lower()
        assert not low.startswith("welcome back")
        assert "today we're looking at" not in low
        assert "let's dive into" not in low


@pytest.mark.asyncio
async def test_divergence_suppressed_while_old_repo_scenes_still_in_flight() -> None:
    """Wrong-repo regression v2 (2026-05-31 01:07): the OLD repo's scenes are
    still IN-FLIGHT (pushed, audible), the queue head + global are the FUTURE
    repo, the visible browser is on the OLD repo, and the transitions flag has
    EXPIRED. The old forward guard only checked the queue head (== future) and
    let divergence navigate to the future repo while VoxCPM was still being
    spoken. The in-flight-aware guard must suppress until the old scenes
    drain."""
    import time as _t
    from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig, _EpisodeCtx, _PushedScene
    from showrunner.segment_plan import SegmentPlan

    old_repo = "https://github.com/OpenBMB/VoxCPM"
    future_repo = "https://github.com/FareedKhan-dev/train-llm-from-scratch"

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True)
    # Queue head belongs to the FUTURE repo (compile-ahead'd browse).
    future_scene = SegmentPlan(title="browse", narration="future browse.", cues=(), source="transition")
    loop._episode_scenes = deque([future_scene])
    loop._scene_episode_ctx = {id(future_scene): _EpisodeCtx(repo_url=future_repo, submitter=None)}
    # OLD repo scene still in-flight (being spoken / awaiting cue completion).
    loop._in_flight = {
        "vox-verdict": _PushedScene(
            segment_id="vox-verdict", target_actions=2, pushed_at=0.0, title="verdict",
            used_fallback=False, episode_repo_url_snapshot=old_repo,
        )
    }
    loop._episode_stream_task = None
    loop._compile_ahead_task = None
    loop._episode_in_transitions = False  # safety timeout already expired
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 45.0
    loop._episode_repo_url = future_repo  # global moved ahead
    loop._safe_visible_url = lambda: old_repo  # browser still on the playing repo
    loop._clock = _t.monotonic
    loop._emit_debug = lambda *a, **k: None

    class _FakeExec:
        def __init__(self):
            self.navigations = []

        async def execute(self, cue):
            if getattr(cue, "op", "") == "navigate":
                self.navigations.append(cue.target)
    loop._executor = _FakeExec()

    result = await loop._next_episode_scene()

    # Suppressed: did NOT navigate to the future repo while VoxCPM is in-flight.
    assert loop._executor.navigations == []
    assert loop._episode_repo_url == future_repo  # not dropped/cleared
    # The queued future-repo head is still served (its own browse cue moves the
    # browser when it's actually spoken), but the divergence guard didn't jump.
    assert result is not None and result.plan is future_scene


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_does_NOT_fire_just_over_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary: cap=2 fires at exactly 2 (tested below) but NOT at 3."""
    loop = _compile_ahead_loop(backlog_cap=2)
    for i in range(3):  # 3 > cap(2)
        loop._episode_scenes.append(f"scene-{i}")
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    import asyncio as _aio
    await _aio.sleep(0)
    assert loop._compile_ahead_task is None
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_with_two_scenes_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sanity check that the new aggressive gate still fires in the
    normal "near end of episode" case."""
    loop = _compile_ahead_loop()
    loop._episode_scenes.append("scene-a")
    loop._episode_scenes.append("scene-b")
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._compile_ahead_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_with_one_scene_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """Still fires with only one scene left — regression guard."""
    loop = _compile_ahead_loop()
    loop._episode_scenes.append("last-scene")
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._compile_ahead_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


def test_maybe_kick_compile_ahead_no_fire_if_stream_in_flight() -> None:
    loop = _compile_ahead_loop()
    loop._episode_stream_complete = False
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._compile_ahead_task is None


@pytest.mark.asyncio
async def test_compile_ahead_runs_real_streaming_path_and_queues_scene(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for the compile-ahead self-reference bug: the kicked task
    must run the REAL _compile_next_episode_streaming (not be no-op'd by its
    own task showing up as an in-flight stream). We drive the real method
    (no monkeypatch of it) down the deterministic standby path and assert a
    scene actually gets queued.

    Before the fix, _maybe_kick_compile_ahead assigned the task to
    _episode_stream_task, and the method's top-guard saw that task as an
    in-flight stream and returned immediately — nothing queued."""
    from unittest.mock import AsyncMock as _AM
    loop = _streaming_loop()
    loop._episode_stream_complete = True
    loop._episode_stream_task = None
    loop._episode_producer_stream = _AM()  # truthy; standby path returns before it's used
    loop._preflight_executor = "exec"
    loop._autonomous_trending_on_empty = True
    # Empty cache → trending branch takes the deterministic standby path
    # (no LLM, no executor needed) and queues a standby scene.
    loop._pending_trending_map = _TMap(entries=(), period="monthly")
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )

    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    # The OUTER task — distinct from the inner stream task — must be set.
    assert loop._compile_ahead_task is not None
    assert loop._episode_stream_task is None  # method's top-guard field untouched by the kick
    await loop._compile_ahead_task

    # The REAL method ran (wasn't no-op'd by seeing its own task) and queued
    # a standby scene.
    assert [s.title for s in loop._episode_scenes] == ["standby"]


@pytest.mark.asyncio
async def test_next_episode_scene_no_double_compile_and_no_reactive_during_compile_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While compile-ahead is mid-flight (inner stream task not created yet —
    e.g. still awaiting produce_trending_pick), the direct drain path must NOT
    select+compile a SECOND episode (no double-select), AND must not fall
    through to reactive — it stays deterministic by serving a standby scene."""
    import asyncio as _aio
    loop = _streaming_loop()
    loop._episode_stream_task = None
    loop._episode_scenes.clear()
    loop._episode_stream_scene_event = _aio.Event()
    loop._episode_stream_scene_wait_sec = 0.05  # short, so the test is fast

    direct = {"n": 0}

    async def fake_compile_next():
        direct["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode", fake_compile_next, raising=False)

    # A compile-ahead task is in flight (slow — doesn't finish during the test).
    release = _aio.Event()

    async def slow_compile_ahead():
        await release.wait()

    loop._compile_ahead_task = _aio.create_task(slow_compile_ahead())
    await _aio.sleep(0)  # let it start

    result = await loop._next_episode_scene()

    assert direct["n"] == 0  # did NOT direct-compile (no double-select)
    # Deterministic episode path: a standby scene is served, NOT None/reactive.
    assert result is not None
    assert result.plan.title == "standby"

    release.set()
    await loop._compile_ahead_task


@pytest.mark.asyncio
async def test_slow_compile_ahead_standby_does_not_clobber_next_episode_globals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If compile-ahead has ALREADY set _episode_repo_url to the next repo and
    is still running, the slow-compile-ahead standby must NOT clear those
    globals (that would corrupt the next episode's divergence guard /
    now-roasting). The standby scene stays repo-less via its own ctx instead."""
    import asyncio as _aio
    loop = _streaming_loop()
    loop._episode_stream_task = None
    loop._episode_scenes.clear()
    loop._scene_episode_ctx = {}
    loop._episode_stream_scene_event = _aio.Event()
    loop._episode_stream_scene_wait_sec = 0.05

    # Compile-ahead has already set the NEXT episode's globals.
    loop._episode_repo_url = "https://github.com/next/repo"
    loop._episode_submitter = "dave"

    direct = {"n": 0}

    async def fake_compile_next():
        direct["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode", fake_compile_next, raising=False)

    release = _aio.Event()

    async def slow_compile_ahead():
        await release.wait()

    loop._compile_ahead_task = _aio.create_task(slow_compile_ahead())
    await _aio.sleep(0)

    result = await loop._next_episode_scene()

    assert direct["n"] == 0
    assert result is not None and result.plan.title == "standby"
    # Finding 5 (2026-05-31): slow compile-ahead is NOT source exhaustion — a
    # fresh repo was found and is being authored. The spoken line must be the
    # neutral "pulling up the next repo" filler, never the "already roasted"
    # exhaustion line.
    from showrunner.autonomous_loop import _COMPILE_WAIT_LINES, _STANDBY_LINES
    assert result.plan.narration in _COMPILE_WAIT_LINES
    assert result.plan.narration not in _STANDBY_LINES
    assert "already roasted" not in result.plan.narration
    # The standby scene is repo-less (its own ctx), NOT the next repo.
    assert result.request.url == ""
    # The next episode's globals are intact — standby did NOT clobber them.
    assert loop._episode_repo_url == "https://github.com/next/repo"
    assert loop._episode_submitter == "dave"

    release.set()
    await loop._compile_ahead_task


@pytest.mark.asyncio
async def test_rejected_plan_leaves_scene_ctx_table_empty() -> None:
    """A plan rejected at commit never reaches push (where ctx is popped), so
    the pusher's reject branch must drop its ctx entry — otherwise the
    id(plan)-keyed table leaks and a later id reuse could bind a new plan to a
    stale episode's verdict."""
    import asyncio as _aio
    from types import SimpleNamespace
    from showrunner.segment_plan import SegmentPlan
    from showrunner.autonomous_loop import AutonomousLoop, _EpisodeCtx

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._scene_episode_ctx = {}
    loop._episode_scenes = deque()
    loop._stop_event = _aio.Event()
    loop._plan_ready = _aio.Event()
    loop._slot_empty = _aio.Event()
    loop._slot_lock = _aio.Lock()
    loop._last_push_at = 0.0
    import time as _t
    loop._clock = _t.monotonic
    loop._config = SimpleNamespace(min_inter_push_sec=0.0, actions_poll_interval_sec=0.01, push_poll_interval_sec=0.01)
    loop._max_scene_goal_reached = lambda: False
    loop._scene_push_budget_exhausted = lambda: False
    loop._next_segment_id = lambda: "seg-reject"
    loop._record_planner_failure = lambda *a, **k: None
    loop._state = SimpleNamespace(last_segment_id="")

    async def _runway_ok():
        return True
    loop._wait_until_runway_low = _runway_ok

    # A ctx-bound episode plan sits in the slot, ready to be committed.
    plan = SegmentPlan(title="verdict", narration="Some narration here.", cues=(), source="episode")
    loop._scene_episode_ctx[id(plan)] = _EpisodeCtx(repo_url="https://github.com/a/prev", submitter="x")
    loop._planned_slot = SimpleNamespace(plan=plan, used_fallback=False, fallback_reason=None)
    loop._plan_ready.set()

    calls = {"n": 0}

    class _RejectingRuntime:
        def accept_plan(self, plan, *, segment_id, **_kw):
            calls["n"] += 1
            # Break the pusher loop after this single reject.
            loop._stop_event.set()
            loop._plan_ready.set()
            return SimpleNamespace(accepted=False, reason="over speech cap")

    loop._runtime = _RejectingRuntime()

    await loop._pusher_worker()

    assert calls["n"] == 1
    assert loop._scene_episode_ctx == {}  # reject path dropped the ctx entry


def test_queued_prev_verdict_scene_persists_its_own_verdict_after_compile_ahead(tmp_path) -> None:
    """State-ownership regression: a previous episode's verdict scene is still
    queued when compile-ahead overwrites the GLOBAL episode state for the next
    episode. When that scene is finally pushed + completed, it must persist the
    PREVIOUS episode's verdict/repo — not the next episode's (None/new)."""
    from showrunner.autonomous_loop import AutonomousLoop, _EpisodeCtx, _PushedScene
    from showrunner.episode_author import Verdict
    from showrunner.segment_plan import SegmentPlan
    from showrunner.verdict_store import VerdictStore

    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._scene_episode_ctx = {}
    loop._episode_scenes = deque()
    loop._verdict_store = store
    loop._episode_verdict_persisted = False

    # Episode A is mid-drain: its verdict scene is queued and bound to A's ctx.
    plan_v = SegmentPlan(title="verdict", narration="Eighty-two out of 100.", cues=(), source="episode")
    ctx_a = _EpisodeCtx(
        repo_url="https://github.com/a/prev", submitter="alice",
        verdict=Verdict(score=82, line="Ship it."),
    )
    loop._episode_append(plan_v, ctx_a)

    # Compile-ahead has overwritten the GLOBALS for episode B.
    loop._episode_repo_url = "https://github.com/b/next"
    loop._episode_submitter = None
    loop._episode_verdict = None

    # The scene resolves to ITS OWN (A's) identity, not the globals.
    repo, sub, verdict = loop._episode_snapshot_for(plan_v)
    assert repo == "https://github.com/a/prev"
    assert sub == "alice"
    assert verdict.score == 82

    # Build the push snapshot exactly as the pusher does, then complete it.
    pushed = _PushedScene(
        segment_id="seg-A-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        episode_verdict_snapshot=verdict,
        episode_repo_url_snapshot=repo,
        episode_submitter_snapshot=sub,
    )
    loop._persist_episode_verdict(pushed)
    store.close()

    # The leaderboard row is the PREVIOUS episode's, keyed correctly.
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT repo, score, submitter FROM repo_scores").fetchall()
    conn.close()
    assert rows == [("a/prev", 82, "alice")]


def test_autonomous_episode_verdict_keeps_null_submitter_after_compile_ahead(tmp_path) -> None:
    """submitter=None is a VALID identity for an autonomous/trending episode,
    not 'missing'. When A has submitter None and a compile-ahead set the global
    submitter to the next (viewer) episode's 'charlie', A's verdict must persist
    with submitter NULL — never charlie."""
    from showrunner.autonomous_loop import AutonomousLoop, _EpisodeCtx, _PushedScene
    from showrunner.episode_author import Verdict
    from showrunner.verdict_store import VerdictStore

    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._scene_episode_ctx = {}
    loop._episode_scenes = deque()
    loop._verdict_store = store
    loop._episode_verdict_persisted = False

    # Episode A: autonomous/trending → submitter is None.
    ctx_a = _EpisodeCtx(
        repo_url="https://github.com/a/auto", submitter=None,
        verdict=Verdict(score=55, line="Mid."),
    )
    pushed = _PushedScene(
        segment_id="seg-A-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        episode_verdict_snapshot=ctx_a.verdict,
        episode_repo_url_snapshot="https://github.com/a/auto",
        episode_submitter_snapshot=None,  # valid None, not "missing"
        episode_ctx=ctx_a,
    )

    # Compile-ahead moved the globals to episode B (a viewer submission).
    loop._episode_repo_url = "https://github.com/b/viewer"
    loop._episode_submitter = "charlie"
    loop._episode_verdict = None

    loop._persist_episode_verdict(pushed)
    store.close()

    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT repo, score, submitter FROM repo_scores").fetchall()
    conn.close()
    # A's row, with NULL submitter — NOT charlie.
    assert rows == [("a/auto", 55, None)]


def test_verdict_arriving_after_push_resolved_at_completion(tmp_path) -> None:
    """The stream yields the verdict SCENE before the Verdict object, so a
    verdict scene pushed in that gap snapshots verdict=None. By COMPLETION the
    episode's ctx has the verdict — resolve it then (even though globals were
    overwritten by a compile-ahead for the next episode)."""
    from showrunner.autonomous_loop import AutonomousLoop, _EpisodeCtx, _PushedScene
    from showrunner.episode_author import Verdict
    from showrunner.verdict_store import VerdictStore

    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._scene_episode_ctx = {}
    loop._episode_scenes = deque()
    loop._verdict_store = store
    loop._episode_verdict_persisted = False

    # The verdict scene was pushed BEFORE the Verdict object arrived: snapshot
    # verdict is None, but the live ctx object is retained on the _PushedScene.
    ctx_a = _EpisodeCtx(repo_url="https://github.com/a/prev", submitter="bob", verdict=None)
    pushed = _PushedScene(
        segment_id="seg-A-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        episode_verdict_snapshot=None,         # not known at push time
        episode_repo_url_snapshot="https://github.com/a/prev",
        episode_submitter_snapshot="bob",
        episode_ctx=ctx_a,
    )

    # Now the Verdict arrives on A's ctx, AND a compile-ahead overwrote the
    # globals for episode B.
    ctx_a.verdict = Verdict(score=64, line="Functional.")
    loop._episode_repo_url = "https://github.com/b/next"
    loop._episode_submitter = None
    loop._episode_verdict = None

    loop._persist_episode_verdict(pushed)
    store.close()

    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT repo, score, submitter FROM repo_scores").fetchall()
    conn.close()
    # A's verdict (resolved from its ctx at completion), not B's None.
    assert rows == [("a/prev", 64, "bob")]


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    import asyncio as _aio
    started = _aio.Event()
    release = _aio.Event()
    calls = {"n": 0}

    async def fake_compile():
        calls["n"] += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    await started.wait()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    release.set()
    await loop._compile_ahead_task
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_returns_within_10ms(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    import asyncio as _aio

    async def fake_compile():
        await _aio.sleep(0.5)  # would block far longer than 10ms if awaited

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    t0 = _time_mod.monotonic()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    elapsed = _time_mod.monotonic() - t0
    assert elapsed < 0.01, f"expected fire-and-forget under 10ms, got {elapsed*1000:.2f}ms"
    # don't leave the background task hanging
    loop._compile_ahead_task.cancel()
    try:
        await loop._compile_ahead_task
    except _aio.CancelledError:
        pass


# ─── Plan §7+§8 Task 14: streaming compile dispatch ────────────────────


@pytest.mark.asyncio
async def test_streaming_compile_queues_transition_scenes_before_roast(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a chat GOOGLE_ACK source with no collapsed callbacks, the deque
    must contain [google_ack_scene, roast_scene_1, roast_scene_2, ...] in order."""
    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    google_scene = _Scene(beat="ack", narration="alex dropped next.js.", cue_intents=())

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/vercel/next.js",
            submitter="alex",
            chat_request_id=42,
            nav_scene=None,
            transition_scenes=(google_scene,),
        )

    async def fake_producer(url, *, memory="", chat_messages=None, submitter=None):
        yield SegmentPlan(title="scene_1", narration="claim.", cues=(), source="episode")
        yield SegmentPlan(title="scene_2", narration="install.", cues=(), source="episode")
        yield Verdict(score=28, line="28/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    titles = [getattr(s, "title", getattr(s, "beat", "")) for s in list(loop._episode_scenes)]
    assert titles[0] == "ack"
    assert "scene_1" in titles and "scene_2" in titles


@pytest.mark.asyncio
async def test_streaming_compile_callback_rows_get_mark_skipped_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a CALLBACK was prepended (collapsed_chat_request_ids set),
    mark_skipped(reason='callback') fires for each ID after the stream completes."""
    skipped: list[tuple[int, str]] = []

    class _Q:
        def mark_skipped(self, row_id: int, reason: str) -> None:
            skipped.append((row_id, reason))
        def mark_fired(self, row_id: int) -> None: ...
        def peek_head(self): return None
        def peek_at(self, _o): return None

    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    loop._chat_queue = _Q()
    cb_scene = _Scene(beat="callback", narration="ari already did this.", cue_intents=())
    google_scene = _Scene(beat="ack", narration="bryn dropped...", cue_intents=())

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/x/y",
            submitter="bryn",
            chat_request_id=99,
            nav_scene=None,
            transition_scenes=(cb_scene, google_scene),
            collapsed_chat_request_ids=(11, 12),
        )

    async def fake_producer(url, *, memory="", chat_messages=None, submitter=None):
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        yield Verdict(score=10, line="10/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    assert (11, "callback") in skipped
    assert (12, "callback") in skipped


@pytest.mark.asyncio
async def test_streaming_compile_trending_branch_uses_cached_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """TRENDING_BROWSE consults _pending_trending_map; calls produce_trending_pick
    to get (entry, pick_scene); then streams roast for entry.repo_url."""
    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    tm = _TMap(
        entries=(_TEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="kuzu-db / kuzu", description="Graph",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),),
        period="today",
    )
    loop._pending_trending_map = tm
    loop._preflight_executor = "exec"

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.TRENDING_BROWSE,
            url="",
            submitter=None,
            chat_request_id=None,
            nav_scene=None,
        )

    pick_scene = _Scene(beat="pick", narration="kuzu-db.", cue_intents=())
    browse_scene = _Scene(beat="browse", narration="chat is quiet.", cue_intents=())

    # produce_trending_pick now returns (entry, browse_scene, pick_scene, trending_map)
    # — a single LLM call yields both transition scenes (de-duped 2026-05-28).
    # The 4th element (trending_map) lets the segment builders ground the LLM's
    # cue_intents against entry selectors so the cursor points at named cards.
    async def fake_pick(executor, client, memory, chat_messages=None, trending_map=None, prior_summary=None):
        # The cached map is threaded in as the source of truth. It's
        # re-filtered at consumption (against the fresh durable roasted set +
        # active slug), so it's an equivalent map by CONTENT, not identity.
        assert trending_map is not None
        assert [e.repo_slug for e in trending_map.entries] == [e.repo_slug for e in tm.entries]
        return tm.entries[0], browse_scene, pick_scene, tm

    async def fake_producer(url, *, memory="", chat_messages=None, submitter=None):
        assert url == "https://github.com/kuzu-db/kuzu"
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        yield Verdict(score=50, line="50/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer
    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    titles = [getattr(s, "title", getattr(s, "beat", "")) for s in list(loop._episode_scenes)]
    assert "browse" in titles
    assert "pick" in titles
    # After consumption, the cache is cleared.
    assert loop._pending_trending_map is None


@pytest.mark.asyncio
async def test_trending_browse_cue_targets_weekly_period_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the ladder fell through to weekly/monthly, the browse segment's
    navigate cue must target /trending?since=<period>, not the daily board."""
    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    tm = _TMap(
        entries=(_TEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="k", description="g",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),),
        period="weekly",
    )
    loop._pending_trending_map = tm
    loop._preflight_executor = "exec"
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    browse_scene = _Scene(beat="browse", narration="back to the weekly board.", cue_intents=())
    pick_scene = _Scene(beat="pick", narration="kuzu.", cue_intents=())

    async def fake_pick(executor, client, memory, chat_messages=None, trending_map=None, prior_summary=None):
        # Return the (re-filtered) map we were handed; its period is weekly.
        return tm.entries[0], browse_scene, pick_scene, trending_map

    async def fake_producer(url, *, memory="", chat_messages=None, submitter=None):
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        yield Verdict(score=50, line="50/100.")

    loop._episode_producer_stream = fake_producer
    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    browse = next(s for s in loop._episode_scenes if getattr(s, "title", "") == "browse")
    page_change = browse.cues[0].cue  # first cue is the navigate/back
    assert page_change.target == "https://github.com/trending?since=weekly"


@pytest.mark.asyncio
async def test_source_exhausted_enqueues_standby_not_reactive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty trending cache (sources exhausted) → deterministic standby scene
    on the episode path. produce_trending_pick is NOT called and there is no
    reactive fall-through."""
    loop = _streaming_loop()
    loop._pending_trending_map = _TMap(entries=(), period="monthly")
    loop._preflight_executor = "exec"
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    called = {"pick": False}

    async def fake_pick(*a, **k):
        called["pick"] = True
        return None

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()

    assert called["pick"] is False  # never reached the LLM pick
    assert [s.title for s in loop._episode_scenes] == ["standby"]
    assert loop._episode_scenes[0].cues == ()  # no page-changing cue
    assert loop._episode_repo_url == ""  # divergence guard inert
    # Finding 5: TRUE source exhaustion DOES get the "already roasted" line.
    from showrunner.autonomous_loop import _STANDBY_LINES
    assert loop._episode_scenes[0].narration in _STANDBY_LINES


@pytest.mark.asyncio
async def test_stale_preflight_cache_refiltered_against_durable_then_standby(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cached entry that got roasted AFTER the preflight ran must be
    re-filtered out at consumption. When that empties the map, we go standby
    rather than re-picking the now-stale entry."""
    from showrunner.show_ledger import EpisodeSummary, ShowLedger
    loop = _streaming_loop()
    tm = _TMap(
        entries=(_TEntry(
            repo_slug="o/roasted-since", repo_url="https://github.com/o/roasted-since",
            headline_text="x", description="d", selector="s", rank=1, language="Py",
        ),),
        period="today",
    )
    loop._pending_trending_map = tm
    loop._preflight_executor = "exec"
    # Simulate: this repo was roasted since the preflight cached the map.
    led = ShowLedger()
    led.record(EpisodeSummary(repo="o/roasted-since", score=50, verdict_line="x", beats=(), submitter=None))
    loop._show_ledger = led
    loop._select_next_episode_source = lambda: _EpisodeSource(
        transition=TransitionKind.TRENDING_BROWSE, url="", submitter=None,
        chat_request_id=None, nav_scene=None,
    )
    called = {"pick": False}

    async def fake_pick(*a, **k):
        called["pick"] = True
        return None

    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()

    assert called["pick"] is False  # re-filter emptied the map → standby
    assert [s.title for s in loop._episode_scenes] == ["standby"]


# ─── §7+§8 fix-up: visit_link balanced scenes don't block ──────────────


from showrunner.autonomous_loop import (
    _scene_blocks_additional_push,
    _scene_blocks_preplanning,
    _scene_returns_to_origin,
)
from showrunner.cues import BrowserCue as _BC
from showrunner.segment_plan import SegmentCue as _SC, SegmentPlan as _SP


def _plan(cues, *, source: str = "episode") -> _SP:
    return _SP(title="t", narration="n", cues=tuple(cues), source=source)


def _cue(op: str, target: str = "") -> _SC:
    return _SC(anchor="x", cue=_BC(op=op, target=target or None))


def test_scene_returns_to_origin_no_page_change() -> None:
    plan = _plan([_cue("highlight", "text=foo"), _cue("point", "text=bar")])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_new_tab_plus_close_tab_balanced() -> None:
    plan = _plan([
        _cue("point", 'css=a[href="x"]'),
        _cue("new_tab", "https://example.com"),
        _cue("close_tab"),
    ])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_click_plus_back_balanced() -> None:
    plan = _plan([
        _cue("click", "css=a"),
        _cue("back"),
    ])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_bare_navigate_is_not_balanced() -> None:
    plan = _plan([_cue("navigate", "https://other.example.com")])
    assert _scene_returns_to_origin(plan) is False


def test_scene_blocks_additional_push_false_for_balanced_visit_link() -> None:
    """Fix 2 rework (2026-05-31): a balanced visit/inspect round-trip does NOT
    dirty the page for PLANNING (keeps the 2026-05-28 no-starvation behavior).
    The 'don't run the next scene's cues on the destination' guarantee is
    enforced by the pusher's round-trip RETURN gate instead (separate tests),
    not by dirtying every page-changing scene here."""
    new_tab_close = _plan([
        _cue("point", 'css=a[href="https://play.ruff.rs/"]'),
        _cue("new_tab", "https://play.ruff.rs/"),
        _cue("close_tab"),
    ])
    assert _scene_blocks_additional_push(new_tab_close) is False
    click_back = _plan([_cue("click", 'css=a[href="/docs"]'), _cue("back")])
    assert _scene_blocks_additional_push(click_back) is False
    assert _scene_blocks_preplanning(click_back) is False
    # A one-way navigate (no return) still blocks push — the page truly changes.
    assert _scene_blocks_additional_push(_plan([_cue("navigate", "https://github.com/x/y")])) is True


def test_scene_blocks_additional_push_true_for_one_way_navigate() -> None:
    """A bare navigate (no return) still blocks — the page genuinely changes."""
    plan = _plan([_cue("navigate", "https://github.com/other/repo")])
    assert _scene_blocks_additional_push(plan) is True


def test_scene_blocks_preplanning_false_for_balanced_visit_link() -> None:
    """Same exemption applied to preplanning."""
    plan = _plan([
        _cue("click", 'css=a[href="/docs"]'),
        _cue("back"),
    ])
    assert _scene_blocks_preplanning(plan) is False


def test_scene_blocks_preplanning_true_for_one_way_click_handoff() -> None:
    """A click-into-link without a follow-up back still blocks preplanning."""
    plan = _plan([_cue("click", 'css=a[href="/elsewhere"]')], source="episode")
    assert _scene_blocks_preplanning(plan) is True


# ─── §7+§8 fix-up: trending browse + pick need REAL nav/click cues ─────

from showrunner.autonomous_loop import (
    _build_trending_browse_segment,
    _build_trending_pick_segment,
)
from showrunner.episode_author import Scene as _AuthScene


def test_browse_segment_has_early_anchored_navigate_to_trending() -> None:
    """Without this cue the visible browser stays on the previous repo
    and the divergence guard cancels the next episode after 1 scene.

    Anchored EARLY (revised 2026-05-28): late-anchored navigate cues
    miss when word_tracker hits prefix_timeout — verified live, the
    MoneyPrinterTurbo run dropped 7 scenes because the navigate marker
    at char_offset=295/304 never reached the executor. Firing the
    navigate near the start gives the page ~10-15s to load before the
    pick scene speaks."""
    scene = _AuthScene(
        beat="browse",
        narration="Chat is quiet. Let's see what's hot today.",
        cue_intents=(),
    )
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    ops = [c.cue.op for c in seg.cues]
    assert "navigate" in ops
    navigate = next(c for c in seg.cues if c.cue.op == "navigate")
    assert navigate.cue.target == "https://github.com/trending"
    # Anchor must be a substring of the narration so word_tracker can
    # bind it to a real spoken word.
    assert navigate.anchor.lower() in scene.narration.lower()
    # Anchor must be in the FIRST half of the narration so the navigate
    # fires before drift accumulates and prefix_timeout fires.
    idx = scene.narration.lower().find(navigate.anchor.lower())
    assert idx < len(scene.narration) // 2, (
        f"navigate anchor {navigate.anchor!r} at offset {idx} should be "
        f"in the first half of narration ({len(scene.narration)} chars)"
    )


def test_pick_segment_has_early_anchored_click_on_entry_selector() -> None:
    """Click anchor is in the FIRST quarter of pick narration so the
    navigation fires within the first second of speech (was: late
    anchor, until 2026-05-29). Late-anchored clicks couldn't survive
    audio stalls — the avatar's mouth had to advance ~12s into pick
    before the click could fire, and if HeyGen's audio pipeline ran
    dry in that window (which it does when the pusher is upstream-
    blocked) the click NEVER fired and the divergence guard dropped
    the whole episode."""
    scene = _AuthScene(
        beat="pick",
        narration="kuzu-db slash kuzu — embedded graph DB. Worth a look.",
        cue_intents=(),
    )
    selector = 'css=a[href$="/kuzu-db/kuzu"]'
    seg = _build_trending_pick_segment(scene, selector)
    ops = [c.cue.op for c in seg.cues]
    assert "click" in ops
    click = next(c for c in seg.cues if c.cue.op == "click")
    assert click.cue.target == selector
    assert click.anchor.lower() in scene.narration.lower()
    # The decisive bit: the click anchor's position must be within the
    # first quarter of the narration so navigation can fire before
    # audio has a chance to stall mid-scene.
    click_pos = scene.narration.lower().find(click.anchor.lower())
    quarter = max(20, len(scene.narration) // 4)
    assert 0 <= click_pos < quarter, (
        f"pick click anchor at char {click_pos} of {len(scene.narration)}; "
        f"expected within first quarter ({quarter}) for stall-resistance"
    )


def test_browse_and_pick_segments_have_source_transition() -> None:
    """Transition source label so the pusher / debug surface can tell
    these apart from roast scenes."""
    browse = _build_trending_browse_segment(
        _AuthScene(beat="browse", narration="x. let's see.", cue_intents=()),
        "https://github.com/trending",
    )
    pick = _build_trending_pick_segment(
        _AuthScene(beat="pick", narration="y. ahead.", cue_intents=()),
        'css=a[href$="/a/b"]',
    )
    assert browse.source == "transition"
    assert pick.source == "transition"


# ─── §7+§8 fix-up: divergence guard suppressed while in transitions ────


def _divergence_loop() -> "AutonomousLoop":
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._safe_visible_url = lambda: "https://github.com/astral-sh/ruff"  # still on prev episode
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    return loop


def test_episode_url_diverged_returns_true_when_url_mismatches_normally() -> None:
    loop = _divergence_loop()
    assert loop._episode_url_diverged() is True


def test_episode_url_diverged_returns_false_when_in_transitions() -> None:
    """The flag protects the codecrafters/markitdown-style early cancel:
    while browse + pick are pending the visible URL HASN'T caught up yet,
    so the URL mismatch is expected — must not cancel."""
    loop = _divergence_loop()
    loop._episode_in_transitions = True
    assert loop._episode_url_diverged() is False


def test_episode_url_diverged_returns_false_when_episode_url_empty() -> None:
    loop = _divergence_loop()
    loop._episode_repo_url = ""
    assert loop._episode_url_diverged() is False


# ─── 2026-05-28 fix: in_transitions safety timeout ────────────────────


def test_in_transitions_safety_timeout_force_clears_after_max_sec() -> None:
    """Live run on 2026-05-28 dropped 39 scenes across 9 episodes because
    the stream's finally block cleared `_episode_in_transitions` ~30s into
    the avatar's ~90s narration — before the click cue had fired.

    The fix: don't clear in finally on stream SUCCESS (let _mark_completed
    clear when visible arrives). To guard against a TRULY broken
    transition (executor crash, 404), `_episode_url_diverged` force-
    clears the flag after `_episode_transition_max_sec`."""
    loop = _divergence_loop()
    # Flag is True; set wall-clock 91s ago to simulate a stuck transition
    # — visible never arrived at the expected URL.
    clock = [1000.0]
    loop._clock = lambda: clock[0]
    loop._episode_in_transitions = True
    loop._episode_in_transitions_set_at = 1000.0
    loop._episode_transition_max_sec = 90.0

    # Within the window: divergence stays False (transition still expected).
    clock[0] = 1085.0  # 85s elapsed — under the 90s cap
    assert loop._episode_url_diverged() is False
    assert loop._episode_in_transitions is True  # flag preserved

    # Past the safety cap: force-clear AND fall through to normal check.
    # `_safe_visible_url` returns the previous repo (not _episode_repo_url),
    # so divergence reports True after the safety force-clear.
    clock[0] = 1095.0  # 95s elapsed — past the cap
    assert loop._episode_url_diverged() is True
    assert loop._episode_in_transitions is False  # safety-cleared
    assert loop._episode_in_transitions_set_at is None


def test_in_transitions_within_window_no_force_clear() -> None:
    """Up until `_episode_transition_max_sec` the flag must stay set
    even when the URL doesn't yet match — that's the WHOLE POINT of
    the flag (allow the transition cues time to fire)."""
    loop = _divergence_loop()
    clock = [500.0]
    loop._clock = lambda: clock[0]
    loop._episode_in_transitions = True
    loop._episode_in_transitions_set_at = 500.0
    loop._episode_transition_max_sec = 90.0

    # 0s, 30s, 60s, 89s — all within the window
    for elapsed in (0, 30, 60, 89):
        clock[0] = 500.0 + elapsed
        assert loop._episode_url_diverged() is False, f"diverged too early at {elapsed}s"
        assert loop._episode_in_transitions is True


# ─── §7+§8 fix-up: flag clears in _mark_completed when projected matches ──


def test_mark_completed_clears_transitions_flag_when_url_matches() -> None:
    """The pick segment's projected_url = entry.repo_url = _episode_repo_url.
    When it completes (audio done + click cue fired + browser arrived),
    `_mark_completed` clears the transitions flag, allowing the divergence
    guard to resume normal operation for roast scenes that follow."""
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._episode_in_transitions = True
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._emit_debug = lambda *_a, **_kw: None  # type: ignore[assignment]

    pushed = _PushedScene(
        segment_id="seg-pick",
        target_actions=0,
        pushed_at=0.0,
        title="pick",
        used_fallback=False,
        spoken_text="...",
        estimated_speech_sec=15.0,
        projected_url="https://github.com/codecrafters-io/build-your-own-x",
    )
    loop._mark_completed(pushed)
    assert loop._episode_in_transitions is False


def test_mark_completed_does_not_clear_flag_when_url_differs() -> None:
    """Previous-episode-last scene completing must NOT clear the flag
    (its projected_url is the OLD URL, not the new _episode_repo_url).
    The flag stays True so the divergence guard remains suppressed
    while the new transition scenes play."""
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._episode_in_transitions = True
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._emit_debug = lambda *_a, **_kw: None  # type: ignore[assignment]
    # The completing scene is title="verdict" so the new persist hook
    # runs on _mark_completed — fixture needs the persist-related attrs
    # even though the test isn't asserting persist behavior.
    loop._verdict_store = None
    loop._episode_verdict = None
    loop._episode_verdict_persisted = False
    loop._episode_submitter = None

    pushed = _PushedScene(
        segment_id="seg-prev-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        spoken_text="...",
        estimated_speech_sec=15.0,
        projected_url="https://github.com/astral-sh/ruff",  # previous episode URL
    )
    loop._mark_completed(pushed)
    assert loop._episode_in_transitions is True  # still True — wait for pick


# ─── §7+§8 fix-up: transition narration over speech cap must auto-trim ───


def test_trending_browse_segment_trims_overlong_narration() -> None:
    """Regression for 2026-05-28: LLM authored a 40-second browse narration,
    compile_segment rejected it as too long, the scene was silently dropped
    via _record_planner_failure (no log line), the navigate cue vanished,
    visible browser stayed on the previous repo → pick's click failed →
    120s watcher timeout → divergence dropped the entire roast."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds

    # ~100 words at 2.5 wps → ~40 sec, well over the 26s cap. Same shape
    # as the actual live failure (enumerating trending repos).
    long_narration = (
        "GitHub trending today's docket fifteen repos quick scan "
        "MoneyPrinterTurbo a thing called taste-skill stop-slop another "
        "thing called stop-slop but different an open-source Salesforce "
        "free domains in HTML an English learning guide that has been "
        "trending since two thousand nineteen markitdown from Microsoft "
        "and then like six consecutive agent harness skill framework "
        "methodology repos that are basically the same README wearing "
        "different hats. This is a support group for people who want to "
        "ship a CLAUDE.md file and call it a product."
    )
    assert estimate_speech_seconds(long_narration) > MAX_SEGMENT_SPEECH_SEC

    scene = _AScene(beat="browse", narration=long_narration, cue_intents=())
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    # Trimmed to within cap (with safety margin).
    assert estimate_speech_seconds(seg.narration) <= MAX_SEGMENT_SPEECH_SEC
    # Anchor must still resolve in the trimmed text (compile_segment would
    # reject otherwise).
    from showrunner.segment_plan import compile_segment
    compile_segment(seg)  # raises if anchor not found OR too long


def test_trending_pick_segment_trims_overlong_narration() -> None:
    """Same protection for the pick scene — the LLM tends to overshoot
    when there are many trending entries to choose from."""
    from showrunner.autonomous_loop import _build_trending_pick_segment
    from showrunner.episode_author import Scene as _AScene
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, compile_segment, estimate_speech_seconds

    long_narration = ("Pick rank four no language. " * 30)  # ~150 words → ~60s
    assert estimate_speech_seconds(long_narration) > MAX_SEGMENT_SPEECH_SEC

    scene = _AScene(beat="pick", narration=long_narration, cue_intents=())
    seg = _build_trending_pick_segment(scene, 'css=a[href$="/x/y"]')
    assert estimate_speech_seconds(seg.narration) <= MAX_SEGMENT_SPEECH_SEC
    compile_segment(seg)


def test_short_transition_narration_is_left_alone() -> None:
    """No trimming when narration already fits."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene

    short = "Chat is quiet. Let's see what's hot today."
    scene = _AScene(beat="browse", narration=short, cue_intents=())
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    assert seg.narration == short  # untouched


# ─── 2026-05-28 fix: trending scenes preserve LLM cue_intents as point cues ───


def _trending_map_with(*slugs: str):
    """Build a TrendingMap with the supplied repo slugs (rank 1..N)."""
    from showrunner.trending_map import TrendingEntry, TrendingMap
    entries = tuple(
        TrendingEntry(
            repo_slug=slug,
            repo_url=f"https://github.com/{slug}",
            headline_text=slug.replace("/", " / "),
            description=f"Description for {slug}",
            selector=f'css=a[href$="/{slug}"]',
            rank=i + 1,
            language="Python",
        )
        for i, slug in enumerate(slugs)
    )
    return TrendingMap(entries=entries, period="today")


def test_browse_segment_grounds_llm_point_cues_against_trending_entries() -> None:
    """The TRENDING_BROWSE prompt MANDATES one item cue per repo the LLM
    names. The builder must emit a `point` SegmentCue (target=entry
    selector) for each cue_intent whose text matches an entry's
    headline_text or repo_slug. Without this, the cursor never moves
    on /trending while the avatar names entries — verified live
    2026-05-28."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene, CueIntent

    tm = _trending_map_with("microsoft/markitdown", "obra/superpowers", "foo/bar")
    # Narration with two named entries the LLM emitted point intents for.
    # nav anchor will be early (first 30% by _find_early_anchor).
    narration = (
        "Alright, hot list today. Microsoft's markitdown sits at eight — "
        "the one corporate parent on this list. Then obra slash superpowers "
        "at rank one with two hundred thousand stars for a bash methodology."
    )
    scene = _AScene(
        beat="browse",
        narration=narration,
        cue_intents=(
            CueIntent(kind="item", text="microsoft/markitdown",
                      anchor="Microsoft's markitdown"),
            CueIntent(kind="item", text="obra/superpowers",
                      anchor="obra slash superpowers"),
        ),
    )
    seg = _build_trending_browse_segment(
        scene, "https://github.com/trending", trending_map=tm,
    )
    ops = [c.cue.op for c in seg.cues]
    targets = [c.cue.target for c in seg.cues]
    # nav cue is present
    assert "navigate" in ops or "back" in ops
    # both point cues grounded against the entry selectors
    assert ops.count("point") == 2
    assert 'css=a[href$="/microsoft/markitdown"]' in targets
    assert 'css=a[href$="/obra/superpowers"]' in targets


def test_browse_segment_always_navigates_to_trending_never_back() -> None:
    """(A) 2026-06-01 — FORWARD-ONLY. Even when leaving a repo page, the browse
    scene uses a deliberate `navigate` to /trending, never `back` (a full GitHub
    reload that read flip-floppy). `current_url` no longer selects back-vs-nav."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene

    narration = "Heading to the list now. Receipts decide the next one we look at."
    scene = _AScene(beat="browse", narration=narration, cue_intents=())
    seg = _build_trending_browse_segment(
        scene, "https://github.com/trending",
        current_url="https://github.com/astral-sh/ruff",
    )
    ops = [c.cue.op for c in seg.cues]
    assert "back" not in ops
    assert "navigate" in ops
    nav_cue = next(c.cue for c in seg.cues if c.cue.op == "navigate")
    assert nav_cue.target == "https://github.com/trending"


def test_browse_segment_uses_navigate_when_not_on_a_repo() -> None:
    """First trending episode (or on a non-repo page like Google):
    no useful history to pop, fall back to a hard `navigate`."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene

    narration = "Chat is quiet. Let's see what's hot today."
    scene = _AScene(beat="browse", narration=narration, cue_intents=())
    # No current_url ⇒ falls back to navigate.
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    ops = [c.cue.op for c in seg.cues]
    assert "navigate" in ops
    assert "back" not in ops
    # Google page or other non-repo: still navigate.
    seg_google = _build_trending_browse_segment(
        scene, "https://github.com/trending",
        current_url="https://www.google.com/search?q=foo",
    )
    ops_google = [c.cue.op for c in seg_google.cues]
    assert "navigate" in ops_google
    assert "back" not in ops_google


def test_browse_segment_drops_point_cue_whose_anchor_is_before_nav() -> None:
    """A point cue can only fire AFTER the navigate/back has landed on
    /trending. If the LLM anchors a point cue earlier in the narration
    than the navigate anchor, the cue would fire on the previous repo's
    DOM and miss (or land on the wrong element). Drop those."""
    from showrunner.autonomous_loop import (
        _build_trending_browse_segment, _find_early_anchor,
    )
    from showrunner.episode_author import Scene as _AScene, CueIntent

    tm = _trending_map_with("foo/bar")
    # Long-enough narration so _find_early_anchor lands somewhere in the middle.
    narration = (
        "Foo slash bar — the one I'm starting with. Let's head back to "
        "trending and see what else is worth a look on the list today."
    )
    early_anchor = _find_early_anchor(narration)
    nav_idx = narration.lower().find(early_anchor.lower())
    # Sanity: the nav anchor must land somewhere; if it's the very first
    # word the "before nav" filter never trips. Pick a cue intent whose
    # anchor appears BEFORE that.
    if nav_idx > 0:
        scene = _AScene(
            beat="browse",
            narration=narration,
            cue_intents=(
                CueIntent(kind="item", text="foo/bar", anchor="Foo slash bar"),
            ),
        )
        seg = _build_trending_browse_segment(
            scene, "https://github.com/trending", trending_map=tm,
        )
        # The point cue was dropped because its anchor is before the nav.
        ops = [c.cue.op for c in seg.cues]
        assert ops.count("point") == 0


def test_post_bridge_early_anchor_skips_prior_repo_bridge() -> None:
    """2026-06-01: force_prior_bridge prepends a prior-repo verdict sentence to
    the browse narration. The navigate-to-/trending cue must anchor AFTER that
    sentence — else the page flips while the avatar is still summarizing the
    PREVIOUS repo ("on trending while still talking about the repo")."""
    from showrunner.autonomous_loop import _post_bridge_early_anchor, _find_early_anchor

    bridged = "Svelte closed out at 78. Alright, let's see what else is trending today on the board."
    a = _post_bridge_early_anchor(bridged)
    assert a and a in bridged
    # The anchor is the TAIL of the bridge sentence (fires the flip as the bridge
    # ends), and the flip happens BEFORE the body/browse patter begins.
    body_start = bridged.find(".") + 1
    assert bridged.lower().find(a.lower()) < body_start      # anchor is within the bridge
    assert "Alright" in bridged[body_start:]                 # body (on trending) follows

    # single-sentence narration (first episode, no bridge) → plain early anchor
    single = "Alright lets see what else is trending on the board today right now."
    assert _post_bridge_early_anchor(single) == _find_early_anchor(single)


def test_pick_segment_grounds_llm_point_cues_before_click() -> None:
    """Pick scene starts already on /trending — point cues can fire
    freely on entries the LLM names in narration. The hardcoded click
    on the chosen entry's selector lands at the end."""
    from showrunner.autonomous_loop import _build_trending_pick_segment
    from showrunner.episode_author import Scene as _AScene, CueIntent

    tm = _trending_map_with("obra/superpowers", "microsoft/markitdown")
    narration = (
        "Microsoft's markitdown looks like the adult here at rank eight. "
        "But obra slash superpowers is the one I'm opening — that's where "
        "the receipts will be."
    )
    scene = _AScene(
        beat="pick",
        narration=narration,
        cue_intents=(
            CueIntent(kind="item", text="microsoft/markitdown",
                      anchor="Microsoft's markitdown"),
            CueIntent(kind="item", text="obra/superpowers",
                      anchor="obra slash superpowers"),
        ),
    )
    seg = _build_trending_pick_segment(
        scene, 'css=a[href$="/obra/superpowers"]', trending_map=tm,
    )
    ops = [c.cue.op for c in seg.cues]
    # At least one point cue (the markitdown one — happens BEFORE the click anchor).
    assert ops.count("point") >= 1
    # The click is still present.
    assert "click" in ops
    click = next(c for c in seg.cues if c.cue.op == "click")
    assert click.cue.target == 'css=a[href$="/obra/superpowers"]'


def test_trending_cue_intents_drop_when_no_entry_match() -> None:
    """If the LLM names a repo not in the trending_map, the point cue
    is dropped (the selector wouldn't resolve on /trending)."""
    from showrunner.autonomous_loop import _build_trending_pick_segment
    from showrunner.episode_author import Scene as _AScene, CueIntent

    tm = _trending_map_with("real/repo")
    scene = _AScene(
        beat="pick",
        narration="Some fake repo here. Opening real/repo for real.",
        cue_intents=(
            CueIntent(kind="item", text="totally/fake", anchor="Some fake repo"),
        ),
    )
    seg = _build_trending_pick_segment(
        scene, 'css=a[href$="/real/repo"]', trending_map=tm,
    )
    ops = [c.cue.op for c in seg.cues]
    # No point cue grounded — only the click.
    assert "point" not in ops
    assert "click" in ops


def test_trending_cue_intents_dedupe_same_entry() -> None:
    """If the LLM emits two cue_intents that both match the same entry,
    only one point cue is emitted (the second is de-duped)."""
    from showrunner.autonomous_loop import _build_trending_pick_segment
    from showrunner.episode_author import Scene as _AScene, CueIntent

    tm = _trending_map_with("obra/superpowers")
    scene = _AScene(
        beat="pick",
        narration=(
            "Obra slash superpowers leads at one. The obra slash superpowers "
            "stars are wild for what amounts to bash. Picking it."
        ),
        cue_intents=(
            CueIntent(kind="item", text="obra/superpowers",
                      anchor="Obra slash superpowers leads"),
            CueIntent(kind="item", text="obra/superpowers",
                      anchor="obra slash superpowers stars"),
        ),
    )
    seg = _build_trending_pick_segment(
        scene, 'css=a[href$="/obra/superpowers"]', trending_map=tm,
    )
    ops = [c.cue.op for c in seg.cues]
    # Exactly one point cue, then the click.
    assert ops.count("point") == 1
    assert ops.count("click") == 1


def test_scene_projected_url_returns_back_target_for_browse_scene() -> None:
    """Regression for 2026-05-29 live run: trending_browse scenes carry a
    `back` cue to /trending, NOT a navigate to the new repo. Without
    treating `back`'s target as the projection, `_scene_projected_url`
    falls back to `scene.request.url` (the NEW episode URL, set so the
    upcoming pick can resolve), and `_mark_completed` then sees
    `projected_url == _episode_repo_url` on browse completion — which
    flips `_episode_in_transitions` to False BEFORE pick's click has
    fired. The divergence guard then drops the entire just-authored
    episode (verified live: ECC, twentyhq/twenty, MoneyPrinterTurbo all
    lost this way).

    Browse's projected destination IS the trending URL the `back` cue
    targets, so projected_url must be /trending — keeping the flag set
    until pick (which has the click) completes."""
    from showrunner.autonomous_loop import _build_trending_browse_segment, _scene_projected_url
    from showrunner.browser_director import BrowserSceneRequest
    from showrunner.episode_author import Scene as _AScene
    from showrunner.llm_scene_planner import ScenePlannerResult

    narration = "Heading back to the list. Receipts decide the next one."
    scene = _AScene(beat="browse", narration=narration, cue_intents=())
    seg = _build_trending_browse_segment(
        scene, "https://github.com/trending",
        current_url="https://github.com/astral-sh/ruff",
    )
    # request.url is the NEW episode's URL (the streaming compile sets
    # this so the upcoming pick scene can resolve to entry.repo_url).
    # The browse scene itself navigates BACK to /trending — not forward
    # to ECC — so projected_url must follow the `back` cue's target.
    request = BrowserSceneRequest(url="https://github.com/affaan-m/ECC", topic="ECC")
    result = ScenePlannerResult(request=request, plan=seg, raw_response="")
    assert _scene_projected_url(result) == "https://github.com/trending"


def test_scene_projected_url_returns_request_url_for_pick_scene() -> None:
    """The pick segment's `click` cue carries only a CSS selector — the
    destination URL isn't in the cue itself. `_scene_projected_url`
    correctly falls back to `scene.request.url` (which IS the picked
    repo URL). This is the path `_mark_completed` uses to clear
    `_episode_in_transitions` once the pick segment lifecycle-completes
    (by which time the click cue has fired and the watcher has
    confirmed the visible URL landed on the new repo)."""
    from showrunner.autonomous_loop import _build_trending_pick_segment, _scene_projected_url
    from showrunner.browser_director import BrowserSceneRequest
    from showrunner.episode_author import Scene as _AScene
    from showrunner.llm_scene_planner import ScenePlannerResult

    narration = "Number two on the list looks interesting — let's check ECC."
    scene = _AScene(beat="pick", narration=narration, cue_intents=())
    seg = _build_trending_pick_segment(scene, 'css=a[href$="/affaan-m/ECC"]')
    request = BrowserSceneRequest(url="https://github.com/affaan-m/ECC", topic="ECC")
    result = ScenePlannerResult(request=request, plan=seg, raw_response="")
    assert _scene_projected_url(result) == "https://github.com/affaan-m/ECC"


# ─── Fix 2 rework (2026-05-31): round-trip cutaway push gate ──────────────────


def test_scene_is_round_trip_cutaway_only_for_balanced_pairs() -> None:
    from showrunner.autonomous_loop import _scene_is_round_trip_cutaway
    assert _scene_is_round_trip_cutaway(_plan([_cue("click", "css=a"), _cue("back")])) is True
    assert _scene_is_round_trip_cutaway(
        _plan([_cue("new_tab", "https://x.example"), _cue("close_tab")])
    ) is True
    # A single back-to-trending (one page op) is NOT a round-trip — must not gate.
    assert _scene_is_round_trip_cutaway(_plan([_cue("back", "https://github.com/trending")])) is False
    assert _scene_is_round_trip_cutaway(_plan([_cue("navigate", "https://github.com/x/y")])) is False
    assert _scene_is_round_trip_cutaway(_plan([_cue("point", "css=a")])) is False


def _result_for(cues, *, url: str):
    from showrunner.browser_director import BrowserSceneRequest
    from showrunner.llm_scene_planner import ScenePlannerResult
    return ScenePlannerResult(
        request=BrowserSceneRequest(url=url, topic="t"),
        plan=_plan(cues), raw_response="",
    )


def test_scene_projected_url_round_trip_projects_to_origin() -> None:
    """Fix 2 (2026-05-31): a round-trip cutaway ends at the ORIGIN, not the
    outbound destination. click+back (no back target) and new_tab+close_tab both
    project to request.url; a back WITH a target (trending browse) keeps it."""
    from showrunner.autonomous_loop import _scene_projected_url
    ORIGIN = "https://github.com/owner/repo"
    # click → back (no back target) → origin
    r1 = _result_for([_cue("click", 'css=a[href="/docs"]'), _cue("back")], url=ORIGIN)
    assert _scene_projected_url(r1) == ORIGIN
    # new_tab → close_tab → origin (NOT the new_tab destination)
    r2 = _result_for([_cue("new_tab", "https://play.example/"), _cue("close_tab")], url=ORIGIN)
    assert _scene_projected_url(r2) == ORIGIN
    # back WITH an explicit target (trending browse, single op) keeps the target
    r3 = _result_for([_cue("back", "https://github.com/trending")], url=ORIGIN)
    assert _scene_projected_url(r3) == "https://github.com/trending"


def _round_trip_event_log(*, returned: bool, segment_id: str = "visit"):
    from showrunner.event_log import EventType
    rows = []
    if returned:
        rows = [{"segment_id": segment_id, "payload": {"cue": {"op": "back"}}}]

    class _EL:
        def by_type(self, etype, *a, **k):
            return rows if etype == EventType.BROWSER_ACTION else []
    return _EL()


def _round_trip_pending_loop(*, returned: bool, visible: str, origin: str):
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._safe_visible_url = lambda: visible
    loop._event_log = _round_trip_event_log(returned=returned)
    loop._in_flight = {
        "visit": _PushedScene(
            segment_id="visit", target_actions=2, pushed_at=0.0, title="demo",
            used_fallback=False, is_round_trip_cutaway=True, projected_url=origin,
        )
    }
    return loop


def test_inflight_round_trip_return_pending_lifecycle() -> None:
    """Fix 2: pending while the return cue hasn't fired / visible still on the
    destination; cleared once the return fired AND visible is back at origin."""
    ORIGIN = "https://github.com/owner/repo"
    DEST = "https://play.example/"
    # Return cue not fired, visible on destination → pending.
    loop = _round_trip_pending_loop(returned=False, visible=DEST, origin=ORIGIN)
    assert loop._inflight_round_trip_return_pending() is True
    # Return cue fired but visible still on destination → still pending.
    loop = _round_trip_pending_loop(returned=True, visible=DEST, origin=ORIGIN)
    assert loop._inflight_round_trip_return_pending() is True
    # Return cue fired AND visible back at origin → cleared.
    loop = _round_trip_pending_loop(returned=True, visible=ORIGIN, origin=ORIGIN)
    assert loop._inflight_round_trip_return_pending() is False
    # A non-round-trip in-flight scene never gates.
    loop._in_flight["visit"].is_round_trip_cutaway = False
    loop = _round_trip_pending_loop(returned=False, visible=DEST, origin=ORIGIN)
    loop._in_flight["visit"].is_round_trip_cutaway = False
    assert loop._inflight_round_trip_return_pending() is False


@pytest.mark.asyncio
async def test_pusher_holds_next_push_until_round_trip_returns() -> None:
    """Integration: while an in-flight round-trip hasn't returned AND there's
    runway to spare, the pusher HOLDS; once it returns, it pushes. Drives the
    real `_pusher_worker`; `_wait_until_runway_low` is stubbed to record whether
    the pusher got PAST the round-trip gate."""
    import asyncio as _aio
    from types import SimpleNamespace
    from showrunner.autonomous_loop import _PushedScene
    ORIGIN = "https://github.com/owner/repo"
    DEST = "https://play.example/"

    def _build(*, returned: bool, visible: str, runway: float = 80.0, prod_est: float = 80.0):
        loop = AutonomousLoop.__new__(AutonomousLoop)
        loop._config = AutonomousLoopConfig(
            episode_mode=True, actions_poll_interval_sec=0.01, min_inter_push_sec=0.0,
            heygen_push_below_sec=45.0,
        )
        loop._stop_event = _aio.Event()
        loop._plan_ready = _aio.Event(); loop._plan_ready.set()
        loop._slot_empty = _aio.Event()
        loop._slot_lock = _aio.Lock()
        loop._planned_slot = object()  # never consumed in this test
        loop._round_trip_hold_logged = False
        loop._emit_debug = lambda *a, **k: None
        loop._max_scene_goal_reached = lambda: False
        loop._scene_push_budget_exhausted = lambda: False
        loop._safe_visible_url = lambda: visible
        loop._event_log = _round_trip_event_log(returned=returned)
        loop._in_flight = {
            "visit": _PushedScene(
                segment_id="visit", target_actions=2, pushed_at=0.0, title="demo",
                used_fallback=False, is_round_trip_cutaway=True, projected_url=ORIGIN,
            )
        }
        # The gate now queries runway to decide hold-vs-bypass (audio uptime).
        _status = SimpleNamespace(
            snapshot=SimpleNamespace(heygen_runway_sec=runway),
            producer_payload={
                "session_id": "s", "producer_estimated_runway_sec": prod_est,
                "runway_clock_source": "player_clock", "player_clock_ready": True,
            },
        )

        async def _status_fn():
            return _status

        reached = {"runway": False}

        async def _fake_runway():
            reached["runway"] = True
            loop._stop_event.set()  # exit the worker right after the gate
            return False

        loop._runtime = SimpleNamespace(status=_status_fn)
        loop._wait_until_runway_low = _fake_runway
        return loop, reached

    # Pending + plenty of runway: pusher HOLDS, never reaches the runway stage.
    loop, reached = _build(returned=False, visible=DEST, runway=80.0, prod_est=80.0)
    task = _aio.create_task(loop._pusher_worker())
    await _aio.sleep(0.05)  # several poll intervals
    assert reached["runway"] is False         # held — next scene NOT pushed
    loop._stop_event.set()
    await task

    # Returned: pusher passes the gate and proceeds to the runway stage.
    loop, reached = _build(returned=True, visible=ORIGIN)
    await _aio.wait_for(loop._pusher_worker(), timeout=1.0)
    assert reached["runway"] is True          # gate cleared — push proceeds


@pytest.mark.asyncio
async def test_round_trip_hold_bypassed_when_runway_low_audio_uptime_wins() -> None:
    """Fix 1 (2026-05-31): the round-trip hold must NEVER starve speech. When the
    return cue is slow/stuck BUT the audio buffer is draining (effective runway
    <= push threshold), the pusher bypasses the hold and pushes anyway — the
    docs-scene starvation where words ended at 202.823s and `back` never fired.
    A frozen avatar is worse than a cue briefly on the cutaway page."""
    import asyncio as _aio
    from types import SimpleNamespace
    from showrunner.autonomous_loop import _PushedScene
    ORIGIN = "https://github.com/owner/repo"
    DEST = "https://play.example/"

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(
        episode_mode=True, actions_poll_interval_sec=0.01, min_inter_push_sec=0.0,
        heygen_push_below_sec=45.0,
    )
    loop._stop_event = _aio.Event()
    loop._plan_ready = _aio.Event(); loop._plan_ready.set()
    loop._slot_empty = _aio.Event()
    loop._slot_lock = _aio.Lock()
    loop._planned_slot = object()
    loop._round_trip_hold_logged = False
    bypassed = {"n": 0}
    def _emit(ev, payload):
        if ev == "round_trip_hold_bypassed_for_audio":
            bypassed["n"] += 1
    loop._emit_debug = _emit
    loop._max_scene_goal_reached = lambda: False
    loop._scene_push_budget_exhausted = lambda: False
    loop._safe_visible_url = lambda: DEST           # still on the destination
    loop._event_log = _round_trip_event_log(returned=False)  # back NOT fired
    loop._in_flight = {
        "visit": _PushedScene(
            segment_id="visit", target_actions=2, pushed_at=0.0, title="docs",
            used_fallback=False, is_round_trip_cutaway=True, projected_url=ORIGIN,
        )
    }
    # Real buffer draining during a STALL: the player clock is frozen/stale
    # (player_clock_ready False), so under #2 M1 returns the wall estimate (3s,
    # the real drain) as runway_sec — NOT a high player-clock value. The pusher
    # trusts runway_sec directly (3s ≤ threshold) → hold bypassed for audio
    # uptime. (A RELIABLE clock with a genuine 90s backlog B would NOT bypass.)
    _status = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=3.0),  # M1 fuses to estimate when stale
        producer_payload={
            "session_id": "s", "producer_estimated_runway_sec": 3.0,  # real buffer low
            "runway_clock_source": "producer_estimate_fuse", "player_clock_ready": False,
        },
    )

    async def _status_fn():
        return _status
    loop._runtime = SimpleNamespace(status=_status_fn)

    reached = {"runway": False}

    async def _fake_runway():
        reached["runway"] = True
        loop._stop_event.set()
        return False
    loop._wait_until_runway_low = _fake_runway

    await _aio.wait_for(loop._pusher_worker(), timeout=1.0)
    # The hold was BYPASSED (audio uptime) and the pusher proceeded to push,
    # even though the round-trip's `back` never fired and we're still on DEST.
    assert reached["runway"] is True
    assert bypassed["n"] >= 1


def test_reading_beat_plan_navigates_then_read_scans_anchors_resolve() -> None:
    """The synthetic reading beat: navigate (early anchor) THEN read_scan (later
    anchor). compile_segment must resolve BOTH anchors against the tag-stripped
    text into markers, navigate firing BEFORE read_scan."""
    import json
    from types import SimpleNamespace
    from showrunner.segment_plan import compile_segment
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(episode_reading_beat=True)
    loop._reading_beat_idx = 0
    repo = "https://github.com/owner/repo"

    plan = loop._reading_beat_plan(repo)
    assert plan.title == "reading_beat" and plan.source == "reading_beat"
    ops = [c.cue.op for c in plan.cues]
    assert ops == ["navigate", "read_scan"]
    assert plan.cues[0].cue.target == repo
    assert plan.cues[1].cue.value == "5000"

    compiled = compile_segment(plan)
    placed: list[tuple[int, str]] = []
    for m in compiled.markers:
        if not m.payload:
            continue
        try:
            op = json.loads(m.payload).get("op")
        except Exception:
            continue
        if op in ("navigate", "read_scan"):
            placed.append((m.char_offset, op))
    placed.sort()
    # both anchors resolved into markers, navigate strictly before read_scan
    assert [op for _, op in placed] == ["navigate", "read_scan"]


def test_reading_beat_murmur_rotates() -> None:
    from types import SimpleNamespace
    from showrunner.autonomous_loop import AutonomousLoop, _READING_BEAT_MURMURS

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(episode_reading_beat=True)
    loop._reading_beat_idx = 0
    n = len(_READING_BEAT_MURMURS)
    seen = [loop._reading_beat_plan("https://github.com/o/r").narration for _ in range(n + 1)]
    assert len(set(seen[:n])) == n          # a full, non-repeating rotation
    assert seen[n] == seen[0]               # then it cycles back


def test_reading_beat_murmurs_fit_the_timing_budget() -> None:
    """Guard the load-bearing timing (2026-06-03 v3 — anchor on the reading VERB):
    the scan fires EARLY, on the reading verb ("read"/"scroll"/"through") near
    the 3rd-4th word, then reads concurrently with the REST of the murmur. The
    old design parked the scan at the 5th-6th word on the false premise that it
    couldn't fire before the README rendered — but `read_scan` waits for the
    README internally (_scroll_readme_into_view), so an early anchor is safe AND
    matches the spoken word (the cursor reads as she says "read", not later).
    `[pause]` is stripped and doesn't count toward speech time; the murmurs stay
    ~18-22 words so the ~5s scan overlaps the talking instead of trailing it."""
    import re
    from showrunner.segment_plan import estimate_speech_seconds
    from showrunner.autonomous_loop import _READING_BEAT_MURMURS

    SCAN_WALL = 5.5   # read_scan value=5000 ≈ 5s + ~0.5s README-readiness wait
    READING_VERBS = ("read", "scroll", "through", "go", "look")
    for murmur, nav, scan in _READING_BEAT_MURMURS:
        stripped = re.sub(r"\[[^\]]+\]", " ", murmur)   # drop voice tags like the alignment text does
        assert nav in stripped and scan in stripped     # anchors resolve in spoken text
        # scan_anchor is a READING verb (so the cursor starts reading on the word
        # she says), not a late noun.
        assert any(v in scan.lower() for v in READING_VERBS), f"scan anchor {scan!r} should be a reading verb"
        words = re.findall(r"\b[\w'-]+\b", stripped)
        total = estimate_speech_seconds(stripped)
        scan_idx = next((i for i, w in enumerate(words) if scan.lower() in w.lower()), None)
        assert scan_idx is not None
        fire_t = (scan_idx / max(1, len(words))) * total
        # Fires EARLY (read_scan waits for render internally, so firing before the
        # page is ready is safe — it just arms the scan): the verb is near the top.
        assert scan_idx <= 5, f"scan {scan!r} should anchor near the top (word {scan_idx + 1}), reading starts as she says it"
        # ...and it READS WHILE the host talks: starts well before the murmur ends.
        assert fire_t <= total * 0.45, f"scan {scan!r} fires too late ({fire_t:.1f}s of {total:.1f}s) — should overlap the talking"
        # ...and the murmur is long enough that the ~5s scan finishes roughly
        # inside it (a small overrun queues harmlessly behind the claim).
        assert fire_t + SCAN_WALL <= total + 2.5, f"scan {scan!r} overruns the murmur ({fire_t + SCAN_WALL:.1f}s vs {total:.1f}s) — lengthen the murmur"


def test_scene_projected_url_explicit_navigate_still_wins() -> None:
    """An explicit `navigate` cue's target is the most unambiguous
    signal of where the scene lands — must still take precedence over
    any later `back` or scene.request.url fallback."""
    from showrunner.autonomous_loop import _scene_projected_url
    from showrunner.browser_director import BrowserSceneRequest
    from showrunner.cues import BrowserCue
    from showrunner.llm_scene_planner import ScenePlannerResult
    from showrunner.segment_plan import SegmentCue, SegmentPlan

    plan = SegmentPlan(
        title="handoff",
        narration="Heading to the docs to confirm the install command.",
        cues=(
            SegmentCue(anchor="docs", cue=BrowserCue(op="navigate", target="https://docs.astral.sh/ruff")),
            # A spurious back cue with a target — navigate above must win.
            SegmentCue(anchor="confirm", cue=BrowserCue(op="back", target="https://github.com/trending")),
        ),
        source="scout_handoff",
    )
    request = BrowserSceneRequest(url="https://docs.astral.sh/ruff", topic="ruff docs")
    result = ScenePlannerResult(request=request, plan=plan, raw_response="")
    assert _scene_projected_url(result) == "https://docs.astral.sh/ruff"


def test_scene_projected_url_back_without_target_uses_request_url() -> None:
    """A back cue with no target URL (legacy `page.go_back()` only)
    can't be used as the projection — fall through to scene.request.url
    as before. Only the trending_browse builder sets `back.target`."""
    from showrunner.autonomous_loop import _scene_projected_url
    from showrunner.browser_director import BrowserSceneRequest
    from showrunner.cues import BrowserCue
    from showrunner.llm_scene_planner import ScenePlannerResult
    from showrunner.segment_plan import SegmentCue, SegmentPlan

    plan = SegmentPlan(
        title="back-no-target",
        narration="Stepping back to where we were.",
        cues=(SegmentCue(anchor="stepping back", cue=BrowserCue(op="back")),),
        source="reactive",
    )
    request = BrowserSceneRequest(url="https://github.com/foo/bar", topic="foo")
    result = ScenePlannerResult(request=request, plan=plan, raw_response="")
    assert _scene_projected_url(result) == "https://github.com/foo/bar"


def test_is_github_repo_url_classifier() -> None:
    """The helper that distinguishes /<owner>/<name> repo URLs from
    everything else (used to pick `back` vs `navigate` on the return)."""
    from showrunner.autonomous_loop import _is_github_repo_url

    # Real repos → use back.
    assert _is_github_repo_url("https://github.com/astral-sh/ruff") is True
    assert _is_github_repo_url("https://github.com/foo/bar") is True
    assert _is_github_repo_url("https://github.com/foo/bar/issues") is True
    # System paths → use navigate.
    assert _is_github_repo_url("https://github.com/trending") is False
    assert _is_github_repo_url("https://github.com/search?q=foo") is False
    assert _is_github_repo_url("https://github.com/settings") is False
    # User profile (single segment) → use navigate (no repo to "go back" from).
    assert _is_github_repo_url("https://github.com/torvalds") is False
    # Non-github → use navigate.
    assert _is_github_repo_url("https://www.google.com/search") is False
    assert _is_github_repo_url("https://docs.astral.sh/ruff") is False
    # Garbage → False (no crash).
    assert _is_github_repo_url("") is False
    assert _is_github_repo_url("not a url") is False


# ─── Item 2 (2026-06-01): standby never leaks into a submitted episode ────

def test_standby_suppressed_while_episode_has_queued_scenes() -> None:
    """A standby (esp. source_exhausted, which clears the repo global) must
    NOT be enqueued while the current episode still has QUEUED scenes. The
    background compile-ahead hit exhaustion while the viewer-submitted sagent
    episode still had its verdict scene queued; the standby appended
    mid-episode and wiped the repo global. Guard: skip + leave globals."""
    loop = _episode_loop(None)
    loop._scene_episode_ctx = {}
    loop._in_flight = {}
    loop._episode_repo_url = "https://github.com/example-org/sagent"
    loop._episode_scenes.append(
        SegmentPlan(title="verdict", narration="38 out of 100.", cues=(), source="episode")
    )

    loop._enqueue_standby_scene(clear_episode_state=True)

    assert [s.title for s in loop._episode_scenes] == ["verdict"]  # no standby appended
    assert loop._episode_repo_url == "https://github.com/example-org/sagent"  # NOT cleared


def test_source_exhausted_standby_suppressed_while_real_scene_in_flight() -> None:
    """An in-flight real-repo scene also blocks the source-exhausted standby
    (which clears globals) — don't wipe an episode still rendering."""
    from showrunner.autonomous_loop import _PushedScene

    loop = _episode_loop(None)
    loop._scene_episode_ctx = {}
    loop._episode_repo_url = "https://github.com/example-org/sagent"
    loop._in_flight = {
        "seg-verdict": _PushedScene(
            segment_id="seg-verdict", target_actions=0, pushed_at=0.0,
            title="verdict", used_fallback=False, spoken_text="…",
            estimated_speech_sec=20.0,
            episode_repo_url_snapshot="https://github.com/example-org/sagent",
        )
    }

    loop._enqueue_standby_scene(clear_episode_state=True)

    assert [s.title for s in loop._episode_scenes] == []  # suppressed
    assert loop._episode_repo_url == "https://github.com/example-org/sagent"  # NOT cleared


def test_standby_enqueued_when_queue_empty_and_idle() -> None:
    """When the queue is empty AND nothing real is in flight (genuine dead
    air), the source-exhausted standby IS enqueued and clears the globals."""
    loop = _episode_loop(None)
    loop._scene_episode_ctx = {}
    loop._in_flight = {}
    loop._episode_repo_url = "https://github.com/old/repo"

    loop._enqueue_standby_scene(clear_episode_state=True)

    assert [s.title for s in loop._episode_scenes] == ["standby"]
    assert loop._episode_repo_url == ""  # cleared on true exhaustion


def test_completion_attribution_uses_scene_repo_not_global() -> None:
    """A scene is logged under ITS OWN repo (bound ctx), never the live
    global which compile-ahead may have advanced to the NEXT repo. A standby
    (repo-less ctx) is logged repo-less even when the global points elsewhere."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene

    loop = _completed_loop_with_store(
        repo_url="https://github.com/Lum1104/Understand-Anything",  # FUTURE global
        score=0, line="", submitter="someone",
    )
    captured: list[dict] = []

    class _FakeConv:
        def append_scene_spoken(self, **kw):
            captured.append(kw)

    loop._show_conversation = _FakeConv()
    standby = _PushedScene(
        segment_id="seg-standby", target_actions=0, pushed_at=0.0,
        title="standby", used_fallback=False,
        spoken_text="The trending board hasn't coughed up anything new.",
        estimated_speech_sec=10.0,
        episode_repo_url_snapshot="",
        episode_submitter_snapshot=None,
        episode_ctx=_EpisodeCtx(repo_url="", submitter=None, verdict=None),
    )

    loop._mark_completed(standby)

    assert len(captured) == 1
    assert captured[0]["repo_url"] is None      # NOT Understand-Anything
    assert captured[0]["repo_slug"] is None
    assert captured[0]["submitter"] is None
    assert captured[0]["scene_title"] == "standby"


# ─── Paste B (2026-06-01): cross-episode phrase avoid-list plumbing ───────

def test_cross_episode_avoid_list_seeds_offenders_and_harvests_verdict_lines() -> None:
    """The memory fed to BOTH the author and reactor carries (a) the seeded
    banned house-style phrases from episode 1, and (b) the verdict lines of
    recent episodes (so a signature line can't recur next repo). The ledger
    persists those cross-session."""
    from showrunner.autonomous_loop import AutonomousLoop
    from showrunner.show_ledger import EpisodeSummary, ShowLedger

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._show_ledger = ShowLedger()

    # Episode 1: no prior episode, but the seed offenders are already banned.
    mem0 = loop._render_host_memory()
    assert "just vibes" in mem0 and "that's the pitch" in mem0
    assert "Repos already roasted" not in mem0  # no episode history yet

    # Record episode 1's verdict line → episode 2's prompt must carry it.
    loop._show_ledger.record(EpisodeSummary(
        repo="example-org/sagent", score=38,
        verdict_line="Thirty-eight. Software or theater — this is theater.",
        beats=("claim", "verdict"), submitter="heyular",
    ))
    mem1 = loop._render_host_memory()
    assert "software or theater" in mem1.lower()   # harvested verdict line
    assert "just vibes" in mem1                     # seed persists
    assert "example-org/sagent" in mem1               # ledger render present


def test_reaction_avoid_phrases_includes_recent_reactions() -> None:
    """The reactor's avoid list adds its OWN recent reaction texts on top of
    the cross-episode set, so two reactions in a row can't share phrasing."""
    from collections import deque as _dq
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._show_ledger = None
    loop._recent_reaction_texts = _dq(["love that take, anyway"], maxlen=6)
    avoid = loop._reaction_avoid_phrases()
    assert "love that take, anyway" in avoid
    assert "just vibes" in avoid  # seed still present


# ─── Q2/#4 (2026-06-01): now-roasting keys off the SPOKEN repo ────────────

def _pushed_scene(seg_id, repo, pushed_at, *, submitter=None):
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    return _PushedScene(
        segment_id=seg_id, target_actions=0, pushed_at=pushed_at,
        title="claim", used_fallback=False, spoken_text="…",
        estimated_speech_sec=20.0,
        episode_ctx=_EpisodeCtx(repo_url=repo, submitter=submitter, verdict=None),
    )


def test_now_roasting_flips_on_spoken_repo_not_compile_ahead() -> None:
    """The now-roasting overlay flips to a repo only when ITS audio is playing
    (its scene is the oldest in-flight = front of the speech queue), not when
    compile-ahead pushed the next episode. Verified bug: the overlay showed the
    next repo while the prior one was still being spoken."""
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._in_flight = {}
    loop._pending_chat_nav = {}
    loop._executor = None
    loop._now_roasting_published_repo = None
    loop._safe_visible_url = lambda: "https://github.com/o/a"  # browser is on A
    published: list = []
    loop._publish_now_roasting_for = lambda repo, sub: published.append((repo, sub))

    # Repo A is the only in-flight scene → spoken AND visible → publish A.
    loop._in_flight = {"a1": _pushed_scene("a1", "https://github.com/o/a", 1.0, submitter="alice")}
    loop._sync_playback_current()
    assert published == [("https://github.com/o/a", "alice")]

    # Compile-ahead pushes B WHILE A is still the oldest (still spoken) →
    # now-roasting must NOT flip to B.
    loop._in_flight["b1"] = _pushed_scene("b1", "https://github.com/o/b", 2.0)
    loop._sync_playback_current()
    assert published == [("https://github.com/o/a", "alice")]  # unchanged

    # A completes → B is spoken-current, BUT the browser is still on A (the pick
    # scene navigates later) → now-roasting must NOT flip yet (2026-06-01 fix 2).
    loop._in_flight.pop("a1")
    loop._sync_playback_current()
    assert published == [("https://github.com/o/a", "alice")]  # still A — visible not on B

    # The pick click lands: visible URL is now B → flip.
    loop._safe_visible_url = lambda: "https://github.com/o/b"
    loop._sync_playback_current()
    assert published[-1] == ("https://github.com/o/b", None)


def test_now_roasting_waits_for_visible_url_to_reach_repo() -> None:
    """Fix 2 (2026-06-01): now-roasting must stay empty/previous until the
    VISIBLE browser URL is actually on the new repo (post-click nav) — not when
    the repo merely becomes spoken-current (the pick scene is still on /trending,
    so flipping then showed the repo over the trending page)."""
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._pending_chat_nav = {}
    loop._executor = None
    loop._now_roasting_published_repo = None
    published: list = []
    loop._publish_now_roasting_for = lambda repo, sub: published.append((repo, sub))
    loop._in_flight = {"p1": _pushed_scene("p1", "https://github.com/o/newrepo", 1.0)}

    # Pick scene is spoken-current, but the browser is still on /trending.
    loop._safe_visible_url = lambda: "https://github.com/trending?since=weekly"
    loop._sync_playback_current()
    assert published == []                       # stays empty — not visible yet

    # A sub-page of the repo also counts as "on the repo".
    loop._safe_visible_url = lambda: "https://github.com/o/newrepo/blob/main/x.py"
    loop._sync_playback_current()
    assert published == [("https://github.com/o/newrepo", None)]


def test_now_roasting_ignores_repo_less_standby() -> None:
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._pending_chat_nav = {}
    loop._executor = None
    loop._now_roasting_published_repo = None
    published: list = []
    loop._publish_now_roasting_for = lambda repo, sub: published.append((repo, sub))
    # A repo-less standby scene is the only thing in flight → nothing published.
    loop._in_flight = {"s1": _pushed_scene("s1", "", 1.0)}
    loop._sync_playback_current()
    assert published == []


# ─── #2 (2026-06-01): reactor prioritizes directed feedback over repo-drops ──

def test_format_tags_directed_feedback_and_deprioritizes_drop() -> None:
    from types import SimpleNamespace
    from showrunner.autonomous_loop import _format_chat_event_for_reactor, _is_directed_at_host

    fb = _format_chat_event_for_reactor(
        SimpleNamespace(twitch_user="someone", text="yooo those reviews suck",
                        github_repo=None, github_url=None)
    )
    assert fb.startswith("[DIRECTED from @someone]")

    drop = _format_chat_event_for_reactor(
        SimpleNamespace(twitch_user="bob", text="check it out",
                        github_repo="o/r", github_url="https://github.com/o/r")
    )
    assert "already acknowledged at its episode" in drop
    assert "do NOT spend the reaction" in drop

    assert _is_directed_at_host("what do you think of this?")
    assert _is_directed_at_host("your takes are mid")
    assert _is_directed_at_host("those reviews suck")
    assert not _is_directed_at_host("deploying to prod now")


# ─── Code-roast: same-repo blob is NOT divergence (2026-06-01) ────────────

def test_same_repo_blob_url_is_not_divergence() -> None:
    """The avatar opening the repo's OWN source files (blob/tree pages under
    the same repo) during a code-review scene is expected, not divergence — a
    jump to a different repo still is."""
    from showrunner.autonomous_loop import AutonomousLoop

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._episode_in_transitions = False
    loop._episode_repo_url = "https://github.com/foo/bar"

    def _visible(url):
        loop._safe_visible_url = lambda: url

    # On the repo root → not diverged.
    _visible("https://github.com/foo/bar")
    assert loop._episode_url_diverged() is False
    # On a blob page of the SAME repo → not diverged (code review).
    _visible("https://github.com/foo/bar/blob/main/src/auth.py")
    assert loop._episode_url_diverged() is False
    # With an #L line fragment → still not diverged.
    _visible("https://github.com/foo/bar/blob/main/src/auth.py#L42")
    assert loop._episode_url_diverged() is False
    # A tree (directory) page of the same repo → not diverged.
    _visible("https://github.com/foo/bar/tree/main/src")
    assert loop._episode_url_diverged() is False
    # A DIFFERENT repo → still divergence.
    _visible("https://github.com/other/repo")
    assert loop._episode_url_diverged() is True


def test_player_clock_starvation_warns_after_sustained_block(caplog) -> None:
    """2026-06-01: a sustained 'player clock not ready' block (no anchor poster
    open → M1 409s every push) must escalate from silent INFO retries to ONE
    loud, throttled WARNING naming the cause — so a 0-push run isn't silent."""
    import logging
    from showrunner.autonomous_loop import AutonomousLoop
    loop = AutonomousLoop.__new__(AutonomousLoop)
    clock = {"t": 1000.0}
    loop._clock = lambda: clock["t"]

    with caplog.at_level(logging.WARNING, logger="showrunner.autonomous_loop"):
        # First rejection: starts the block clock, no warning yet.
        loop._note_player_clock_rejection("player clock not ready")
        assert not [r for r in caplog.records if "player_clock_starved" in r.getMessage()]
        # Still blocked 25s later → one loud WARNING naming the wrapper/anchor.
        clock["t"] += 25.0
        loop._note_player_clock_rejection("player clock not ready")
    warns = [r.getMessage() for r in caplog.records if "player_clock_starved" in r.getMessage()]
    assert len(warns) == 1
    assert "http://127.0.0.1:8765/" in warns[0]
    assert "clock=off" in warns[0]


def test_player_clock_block_resets_on_non_clock_reason() -> None:
    """A non-clock rejection (or a successful push) clears the block so the
    starvation warning only fires for a genuine continuous clock block."""
    from showrunner.autonomous_loop import AutonomousLoop
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._clock = lambda: 5.0
    loop._note_player_clock_rejection("player clock not ready")
    assert loop._player_clock_block_since is not None
    loop._note_player_clock_rejection("runway too high")   # different reason
    assert loop._player_clock_block_since is None


def test_persist_verdict_writes_score_reveal_at_speak_time(tmp_path) -> None:
    """FIX 2: at verdict audio-complete (speak time), the loop writes the
    score-stamp reveal file with the repo + score so the M1 overlay slams in."""
    import json
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene
    from showrunner.episode_author import Verdict as _V
    from showrunner.events import EventType as _ET

    class _EL:
        def by_type(self, etype, limit=500):
            if etype == _ET.BROWSER_ACTION:
                return [{"segment_id": "v", "payload": {"marker_type": "CUE",
                         "cue": {"op": "point", "target": "x"}}}]
            return []
        def append(self, event): pass

    class _VS:
        def record(self, *, repo, score, verdict_line="", submitter=None):
            return True

    reveal_path = tmp_path / "score_reveal.json"
    loop = _episode_loop(lambda url: None, seed="https://github.com/a/b")
    loop._event_log = _EL()
    loop._verdict_store = _VS()
    loop._persisted_verdict_segment_ids = set()
    loop._episode_verdict_persisted = False
    loop._episode_in_transitions = False
    loop._show_conversation = None
    loop._score_reveal_state_path = reveal_path
    loop._safe_visible_url = lambda: "https://github.com/a/b"
    import time as _t
    loop._clock = _t.monotonic
    from types import SimpleNamespace
    loop._state = SimpleNamespace(scenes_completed=0, consecutive_browser_failures=0)

    t0 = loop._clock()
    pushed = _PushedScene(
        segment_id="v", target_actions=1, pushed_at=t0, title="verdict",
        used_fallback=False, blocks_additional_push=False,
        estimated_speech_sec=20.0, first_observed_at=t0,
        episode_ctx=_EpisodeCtx(repo_url="https://github.com/a/b", submitter=None,
                                verdict=_V(score=63, line="Sixty-three.")),
    )
    loop._in_flight = {"v": pushed}
    # Before audio-complete → no reveal yet.
    loop._resolve_in_flight_once(now=t0 + 2.0)
    assert not reveal_path.exists()
    # After audio-complete → reveal written with the score.
    loop._resolve_in_flight_once(now=t0 + 21.0)
    data = json.loads(reveal_path.read_text())
    assert data["repo"] == "a/b" and data["score"] == 63 and data["reveal_id"] == "v"


# ─── roasted-aware + LLM chat-drop ack (2026-06-02) ──────────────────────────
class _SkipRecordingAckQueue:
    """_AckQueue + mark_skipped recording, for the roasted-recall path."""
    def __init__(self, head):
        self._head = head
        self.skipped: list = []
    def peek_head(self):
        return self._head
    def mark_skipped(self, row_id, reason):
        self.skipped.append((row_id, reason))


class _RoastedVerdictStore:
    def __init__(self, roasted: set[str], summary=None):
        self._roasted = {s.lower() for s in roasted}
        self._summary = summary
    def all_roasted_slugs(self, *, within_hours=None):
        return frozenset(self._roasted)
    def latest_summary(self, slug):
        return self._summary if slug.lower() in self._roasted else None


@pytest.mark.asyncio
async def test_chat_ack_recalls_verdict_for_already_roasted_drop() -> None:
    """A re-drop of an already-roasted repo recalls the prior verdict in the ack
    (not the generic teaser) — but the row is LEFT PENDING so it re-roasts (chat
    drops re-roast by default, 2026-06-02). Template-fallback path (no LLM
    client) still recalls the score."""
    from types import SimpleNamespace
    loop = _chat_priority_loop()
    loop._episode_client = None  # force the template fallback
    prior = SimpleNamespace(repo="owner/requested", score=37, verdict_line="All vibes, no tests.")
    loop._verdict_store = _RoastedVerdictStore({"owner/requested"}, summary=prior)
    loop._chat_queue = _SkipRecordingAckQueue(_AckHead())  # head repo = owner/requested

    await loop._maybe_enqueue_chat_ack()

    front = loop._episode_scenes[0]
    assert front.title == "chat_ack_pending"
    assert "37" in front.narration            # the prior score is recalled
    assert "board" not in front.narration.lower()  # NOT the generic "put it on the board" teaser
    # The row stays PENDING — NOT skipped — so the selector re-roasts it.
    assert loop._chat_queue.skipped == []


@pytest.mark.asyncio
async def test_chat_ack_uses_llm_when_client_present() -> None:
    """The ack is LLM-authored when a client is available (fresh drop)."""
    loop = _chat_priority_loop()
    loop._verdict_store = _RoastedVerdictStore(set())  # fresh — not roasted

    class _Client:
        def __init__(self):
            self.calls = 0
        async def complete(self, *, system, messages):
            self.calls += 1
            return "[dry] alright kit, owner/requested — let's see if it's real."

    loop._episode_client = _Client()

    await loop._maybe_enqueue_chat_ack()

    front = loop._episode_scenes[0]
    assert front.title == "chat_ack_pending"
    assert front.narration == "[dry] alright kit, owner/requested — let's see if it's real."
    assert loop._episode_client.calls == 1
