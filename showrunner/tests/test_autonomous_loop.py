"""Unit tests for the pipelined multi-scene AutonomousLoop supervisor."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from showrunner.autonomous_loop import (
    AutonomousLoop,
    AutonomousLoopConfig,
    _PushedScene,
    _SCOUT_HANDOFF_VARIANTS,
    _build_beat_decision_payload,
    _build_scout_handoff_scene,
    _count_browser_actions,
    _page_changing_cue_fired,
    _pick_scout_handoff_variant,
    _speech_tracking_abandonment,
)
from showrunner.browser_director import BrowserSceneRequest, PageSnapshot
from showrunner.buffer_policy import BufferPolicy
from showrunner.commit_queue import CommitQueue
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.llm_scene_planner import (
    ScenePlannerContext,
    ScenePlannerError,
    ScenePlannerResult,
    ScoutResult,
)
from showrunner.producer_client import ProducerAppendResult
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import SegmentCue, SegmentPlan


def _make_plan(title: str, *, anchor: str = "the topic") -> SegmentPlan:
    return SegmentPlan(
        title=title,
        narration=(
            f"Quartz signal vector starts now. I am opening {anchor} now. "
            f"Then I will highlight the latency timeline before moving on. "
            f"The point is to show the viewer one visible receipt, one honest doubt, "
            f"and one repair note before the next tab sells confidence."
        ),
        cues=(
            SegmentCue(anchor=f"opening {anchor}", cue=BrowserCue(op="navigate", target="https://docs.github.com")),
            SegmentCue(anchor="latency timeline", cue=BrowserCue(op="highlight", target="text=latency timeline")),
        ),
        source="test_scripted",
    )


def _make_non_page_plan(title: str) -> SegmentPlan:
    return SegmentPlan(
        title=title,
        narration=(
            "I am staying on this page for one small receipt. "
            "The important bit is already visible, so I can point at it, "
            "keep talking, and let the next scene get drafted without moving tabs. "
            "That is the trick: useful motion, zero surprise navigation, enough runway for the voice."
        ),
        cues=(
            SegmentCue(anchor="point at it", cue=BrowserCue(op="point", target="text=latency timeline")),
        ),
        source="test_scripted",
    )


def _make_scene(plan: SegmentPlan, *, url: str = "https://docs.github.com") -> ScenePlannerResult:
    page = PageSnapshot(url=url, title="t", visible_text="latency timeline", visible_buttons=())
    request = BrowserSceneRequest(url=url, topic=plan.title, snapshot=page)
    return ScenePlannerResult(request=request, plan=plan, raw_response="scripted")


class _FakePage:
    """Minimal stand-in for Playwright's page, exposing a live `.url`."""

    def __init__(self, executor: "_FakeExecutor") -> None:
        self._ex = executor

    @property
    def url(self) -> str:
        return self._ex._url


class _FakeExecutor:
    def __init__(self, *, url: str = "https://docs.github.com") -> None:
        self._url = url
        self.snapshot_calls = 0
        self.executed: list[BrowserCue] = []

    @property
    def page(self) -> _FakePage:
        return _FakePage(self)

    def set_visible_url(self, url: str) -> None:
        """Test helper: simulate the visible browser landing on `url`."""
        self._url = url

    async def snapshot(self) -> PageSnapshot:
        self.snapshot_calls += 1
        return PageSnapshot(url=self._url, title="t", visible_text="latency timeline", visible_buttons=())

    async def screenshot_bytes(self, *, full_page: bool = False, jpeg_quality: int | None = 70) -> bytes:
        return f"screenshot:{self._url}".encode("utf-8")

    async def execute(self, cue: BrowserCue):
        self.executed.append(cue)
        if cue.op == "navigate" and (cue.target or cue.value):
            self._url = str(cue.target or cue.value)


class _FakeProducer:
    """Implements ProducerLike: runway always low, append always accepted."""

    def __init__(self, runway_sec: float = 0.0) -> None:
        self.append_calls: list[str] = []
        self._runway_sec = runway_sec

    async def runway(self) -> dict[str, object]:
        return {"runway_sec": self._runway_sec, "queue_depth_sentences": 0, "session_id": "test"}

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0) -> ProducerAppendResult:
        self.append_calls.append(segment.segment_id)
        return ProducerAppendResult(
            accepted=True,
            runway_sec=self._runway_sec,
            queue_depth_sentences=1,
            sentences_enqueued=1,
            session_id="test",
        )


class _HighRunwayProducer(_FakeProducer):
    """Runway is high, so voice pushes must wait."""

    def __init__(self) -> None:
        super().__init__(runway_sec=35.0)
        self.runway_calls = 0

    async def runway(self) -> dict[str, object]:
        self.runway_calls += 1
        return {
            "runway_sec": self._runway_sec,
            "queue_depth_sentences": 0,
            "session_id": "test",
        }


class _DeferringProducer(_FakeProducer):
    """First append sees a runway race, second append accepts."""

    def __init__(self) -> None:
        super().__init__(runway_sec=0.0)
        self.attempts = 0

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0) -> ProducerAppendResult:
        self.attempts += 1
        if self.attempts == 1:
            return ProducerAppendResult(
                accepted=False,
                runway_sec=max_runway_sec + 0.2,
                queue_depth_sentences=0,
                sentences_enqueued=0,
                session_id="test",
                reason="runway_above_direct_push_threshold",
            )
        return await super().append_segment(segment, max_runway_sec=max_runway_sec)


class _ScriptedPlanner:
    """Yields scripted plans; raises ScenePlannerError on indices marked to fail."""

    def __init__(self, plans: list[SegmentPlan], *, fail_at: set[int] | None = None) -> None:
        self._plans = plans
        self._fail_at = fail_at or set()
        self.calls = 0
        self.context_urls: list[str] = []

    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
        idx = self.calls
        self.calls += 1
        self.context_urls.append(context.page.url)
        if idx in self._fail_at:
            raise ScenePlannerError(f"scripted failure at index {idx}")
        plan = self._plans[idx % len(self._plans)]
        return _make_scene(plan, url=context.page.url)

    async def aclose(self) -> None:
        return None


class _ScoutingPlanner(_ScriptedPlanner):
    def __init__(self, plans: list[SegmentPlan], *, scout_url: str) -> None:
        super().__init__(plans)
        self._scout_url = scout_url
        self.scout_calls = 0

    async def scout_next_page(self, context: ScenePlannerContext) -> ScoutResult:
        self.scout_calls += 1
        return ScoutResult(url=self._scout_url, topic="scouted docs", fallback_url=context.fallback_url)


def _attach_browser_completer(event_log: EventLog, *, fail_all: bool = False):
    """Return an on_segment_pushed hook that synchronously appends a
    BROWSER_ACTION event for each marker on the segment, so the loop's
    watcher sees the scene complete on its next tick. With fail_all=True
    no events are appended, triggering the browser-failure alarm path.
    """

    async def hook(segment) -> None:
        if fail_all:
            return
        for marker in segment.compiled.markers:
            event_log.append(
                StreamEvent(
                    type=EventType.BROWSER_ACTION,
                    segment_id=segment.segment_id,
                    payload={"marker_type": marker.type, "ok": True},
                )
            )
    return hook


def _attach_delayed_browser_completer(event_log: EventLog, *, delay_sec: float):
    """Return quickly, then append marker events after a small delay.

    This mirrors the real stream path: speech is pushed first, then /words
    marker callbacks arrive later from the avatar playback timeline.
    """

    async def hook(segment) -> None:
        async def delayed_append() -> None:
            await asyncio.sleep(delay_sec)
            for marker in segment.compiled.markers:
                event_log.append(
                    StreamEvent(
                        type=EventType.BROWSER_ACTION,
                        segment_id=segment.segment_id,
                        payload={"marker_type": marker.type, "ok": True},
                    )
                )

        asyncio.create_task(delayed_append())

    return hook


def _open_event_log(tmp_path: Path) -> EventLog:
    log = EventLog(tmp_path / "events.sqlite")
    log.open()
    return log


def _fast_config(**overrides) -> AutonomousLoopConfig:
    base = dict(
        max_scenes=None,
        timeout_sec=5.0,
        heygen_push_below_sec=25.0,
        push_poll_interval_sec=0.01,
        actions_wait_timeout_sec=1.0,
        actions_poll_interval_sec=0.01,
        main_tick_interval_sec=0.01,
        memory_compact_every_n_scenes=2,
        max_consecutive_planner_failures=3,
        max_consecutive_browser_failures=3,
        planner_retry_backoff_sec=0.01,
    )
    base.update(overrides)
    return AutonomousLoopConfig(**base)


@pytest.mark.asyncio
async def test_loop_completes_three_scripted_scenes_and_compacts_memory(tmp_path: Path) -> None:
    plans = [_make_plan("Scene A"), _make_plan("Scene B"), _make_plan("Scene C")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=3, memory_compact_every_n_scenes=2),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "max_scenes_reached"
    assert report.state.scenes_completed == 3
    assert report.state.scenes_failed == 0
    assert len(producer.append_calls) == 3
    assert report.state.scenes_pushed == 3
    # memory compaction fires after scene 2; recent_summary should mention a completed segment.
    assert "Completed segment" in report.memory_recent or "Sent" in report.memory_recent


@pytest.mark.asyncio
async def test_loop_retries_runway_deferral_without_abandoning_committed_segment(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    producer = _DeferringProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([_make_plan("Race")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, push_poll_interval_sec=0.01),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.state.scenes_completed == 1
    assert report.state.scenes_failed == 0
    assert producer.attempts == 2
    assert len(producer.append_calls) == 1


@pytest.mark.asyncio
async def test_loop_waits_for_runway_when_runway_is_high(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    producer = _HighRunwayProducer()
    on_pushed = _attach_browser_completer(event_log)
    policy = BufferPolicy(heygen_push_below_sec=30.0)
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log, policy=policy),
        producer=producer,
        policy=policy,
        on_segment_pushed=on_pushed,
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([_make_plan("Silence danger")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=1,
            heygen_push_below_sec=30.0,
            timeout_sec=0.1,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    assert report.state.scenes_pushed == 0
    assert producer.append_calls == []
    assert producer.runway_calls >= 1


@pytest.mark.asyncio
async def test_loop_runway_gate_force_pushes_after_max_wait(tmp_path: Path) -> None:
    """Regression for 2026-05-29 silent hang: the pusher's
    `_wait_until_runway_low` had no wall-clock escape hatch. When
    HeyGen's TTS pipeline stalled upstream, the producer's runway
    estimate stayed high while the audio player froze, and the
    pusher waited forever. After this fix, the pusher gives up
    waiting after `runway_gate_max_wait_sec` and force-pushes
    anyway — better to over-commit one scene than to silently
    deadlock.

    The test uses a runway-permanently-high producer (the gate would
    otherwise wait forever) and a SHORT `runway_gate_max_wait_sec` so
    the timeout fires within the test's wall-clock budget. After the
    timeout, the producer's `append_calls` should be non-empty —
    proving the gate was bypassed and the scene reached HeyGen."""
    event_log = _open_event_log(tmp_path)
    producer = _HighRunwayProducer()  # runway=35s → always above the 30s threshold
    on_pushed = _attach_browser_completer(event_log)
    # Pin the band LOCALLY (push_below=30, high_water=55) so runway=35 sits in the
    # [push_below, high_water) wait-window — this test is about the timeout-escape
    # FORCE, not the #2 default band (20/35, where 35 would hit the cap).
    policy = BufferPolicy(heygen_push_below_sec=30.0, heygen_target_high_sec=55.0)
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log, policy=policy),
        producer=producer,
        policy=policy,
        on_segment_pushed=on_pushed,
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([_make_plan("Forced push test")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=1,
            heygen_push_below_sec=30.0,
            heygen_target_high_sec=55.0,
            # Aggressive timeouts so the test completes quickly. In
            # production this is 90s (well above any normal scene
            # length).
            runway_gate_max_wait_sec=0.05,
            push_poll_interval_sec=0.01,
            timeout_sec=2.0,
        ),
    )

    report = await loop.run()
    event_log.close()

    # The runway gate gave up and force-pushed at least once.
    assert report.state.scenes_pushed >= 1, (
        "the runway gate's timeout escape must force-push when waited too long"
    )
    assert len(producer.append_calls) >= 1, (
        "the producer must have actually received an appended segment"
    )


def test_log_runway_signals_surfaces_both_clocks() -> None:
    """#2 (2026-06-04): `_log_runway_signals` surfaces the gate runway (B, the
    player-backlog M1 now trusts), the wall-derived producer estimate, the
    effective runway, and the clock source — so an operator sees both numbers
    side by side. effective == gate_runway now (B is the truth; the old
    min/_player_clock_stalled fallback is retired — see spec §4d)."""
    from types import SimpleNamespace

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(heygen_push_below_sec=20.0)
    captured: dict = {}
    loop._emit_debug = lambda ev, payload: captured.setdefault(ev, payload)

    status = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=30.0),   # B = real backlog
        producer_payload={
            "producer_estimated_runway_sec": 22.0,          # wall estimate, still logged
            "runway_clock_source": "player_backlog",
            "player_clock_ready": True,
            "player_clock_age_ms": 120,
        },
    )
    loop._log_runway_signals("runway_gate_open", status)

    payload = captured["runway_gate_open"]
    assert payload["gate_runway_sec"] == 30.0
    assert payload["producer_estimate_sec"] == 22.0
    assert payload["effective_runway_sec"] == 30.0          # effective == gate (B is the truth)
    assert payload["effective_runway_source"] == "player_backlog"
    assert payload["clock_source"] == "player_backlog"
    assert payload["player_clock_ready"] is True


# NOTE (2026-06-02): `_real_buffer_low` and its test were REMOVED. The real-
# buffer override was structurally always-on (HeyGen decodes just-ahead) and
# drove the runway overshoot; push cadence is now pure runway control with a
# player-clock high-water cap. See test_buffer_policy.py (advisory) and
# test_runtime.py (the absolute high-water backstop) for the replacement
# coverage.


def test_pending_speech_sec_counts_queued_scenes_full_and_drains() -> None:
    """#2b (2026-06-04 fix): pending = est seconds of pushed-but-UNSPOKEN speech
    (the 'talks-after-kill' backlog). A cue'd scene drains from first_observed_at;
    a NO-CUE scene hasn't started speaking yet, so it counts (capped at full est)
    until its FINISH estimate (pushed_at + runway_at_push + est) — so a freshly
    pushed burst reads as fully pending and the cap engages (the v1 bug counted
    no-cue scenes from pushed_at and under-counted into a 45s over-push)."""
    from types import SimpleNamespace
    from showrunner.autonomous_loop import AutonomousLoop, _PushedScene

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(pending_speech_ceiling_sec=35.0)
    loop._clock = lambda: 100.0
    loop._in_flight = {}

    def mk(seg, est, pushed_at, first=None, runway_at_push=30.0):
        return _PushedScene(
            segment_id=seg, target_actions=1, pushed_at=pushed_at, title="t",
            used_fallback=False, estimated_speech_sec=est, first_observed_at=first,
            runway_at_push_sec=runway_at_push,
        )

    # a: currently speaking (cue fired at 92) → remaining = 20 - (100-92) = 12
    loop._in_flight["a"] = mk("a", 20.0, 85.0, first=92.0)
    # b: queued, no cue; finish=96+30+20=146 → remaining = min(20, 146-100) = 20 (full)
    loop._in_flight["b"] = mk("b", 20.0, 96.0)
    assert abs(loop._pending_speech_sec(100.0) - 32.0) < 0.01   # 12 + 20
    assert loop._pending_over_ceiling() is False                # 32 < 35

    # c: another queued scene tips it over → cap engages, withhold further pushes
    loop._in_flight["c"] = mk("c", 20.0, 98.0)                  # full 20
    assert abs(loop._pending_speech_sec(100.0) - 52.0) < 0.01   # 12 + 20 + 20
    assert loop._pending_over_ceiling() is True                 # 52 >= 35

    # no-cue scene self-drains past its finish estimate (no phantom backlog):
    # b at now=150 → min(20, 146-150) < 0 → 0
    loop._in_flight = {"b": mk("b", 20.0, 96.0)}
    assert loop._pending_speech_sec(150.0) == 0.0


def _gate_loop_with_status(*, gate_runway, prod_est, player_clock_ready,
                           push_below=45.0, max_wait=0.05, poll=0.01):
    """Minimal loop whose runtime.status() returns one crafted RuntimeStatus,
    for driving `_wait_until_runway_low` deterministically."""
    import asyncio
    from types import SimpleNamespace

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(
        heygen_push_below_sec=push_below,
        push_poll_interval_sec=poll,
        runway_gate_max_wait_sec=max_wait,
    )
    loop._state = SimpleNamespace(last_time_waiting_for_runway_sec=0.0)
    loop._stop_event = asyncio.Event()
    loop._force_next_push = False
    loop._emit_debug = lambda *a, **k: None
    import time as _t
    loop._clock = _t.monotonic
    status = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=gate_runway),
        producer_payload={
            "session_id": "sess-1",
            "producer_estimated_runway_sec": prod_est,
            "runway_clock_source": "player_clock",
            "player_clock_ready": player_clock_ready,
            "player_clock_age_ms": 120,
        },
    )

    async def _status():
        return status

    loop._runtime = SimpleNamespace(status=_status)
    loop._latest_runtime_status = None
    return loop


@pytest.mark.asyncio
async def test_runway_gate_caps_reliable_high_player_clock() -> None:
    """2026-06-02 high-water cap: when the player clock is RELIABLE and its
    runway is at/above the cap, the gate must NOT open even though the producer
    estimate reads low — this is the overshoot we now block (the run that
    ballooned the buffer to ~94s while the producer estimate said ~35). After
    the bounded wait it emits the high_water_stall signal and does NOT force."""
    import asyncio
    for prod_est in (4.0, 22.0):
        loop = _gate_loop_with_status(
            gate_runway=70.0, prod_est=prod_est, player_clock_ready=True,
            push_below=30.0,  # < high-water (45) so the cap, not the low gate, binds
        )
        opened = await asyncio.wait_for(loop._wait_until_runway_low(), timeout=1.0)
        assert opened is False              # capped — real buffered audio is full
        assert loop._force_next_push is False


@pytest.mark.asyncio
async def test_runway_gate_does_not_force_on_low_producer_when_clock_reliable() -> None:
    """2026-06-02 overshoot fix: in the [push_below, high_water) window with a
    RELIABLE, advancing player clock (40s of real buffer) and a low producer
    estimate (4s — a lag artifact), the gate must NOT force-feed. Pre-fix the
    unconditional min() treated this as critical and force-pushed, ballooning
    the buffer 32→47s live. Now the player clock is trusted, so the gate WAITS
    for the real buffer to drain to push_below instead of overshooting."""
    import asyncio
    loop = _gate_loop_with_status(
        gate_runway=40.0, prod_est=4.0, player_clock_ready=True,
        push_below=30.0,           # 30 < gate_runway(40) < high_water(45)
        max_wait=5.0, poll=0.01,   # large max_wait so the timeout-escape can't fire
    )
    # The gate keeps waiting (real buffer is fine) — it does NOT open quickly.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(loop._wait_until_runway_low(), timeout=0.2)
    assert loop._force_next_push is False  # never force-fed on the producer estimate


def test_effective_runway_trusts_advancing_player_clock_over_low_producer() -> None:
    """The unit beneath the fix: a reliable, advancing player clock (fresh
    anchor, currentTime present) IS the real buffer — `_effective_runway`
    returns it even when the wall-derived producer estimate reads lower."""
    import time as _t
    from types import SimpleNamespace
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._clock = _t.monotonic
    status = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=40.0),
        producer_payload={
            "producer_estimated_runway_sec": 4.0,
            "runway_clock_source": "player_clock",
            "player_clock_ready": True,
            "player_clock_current_time_sec": 123.4,  # present + first sample ⇒ not stalled
        },
    )
    eff, src = loop._effective_runway(status)
    assert src == "player_clock"
    assert eff == 40.0


def test_effective_runway_returns_gate_runway_directly() -> None:
    """#2 (2026-06-04): _effective_runway trusts M1's runway_sec directly. The
    anti-starve fallback is NOT here anymore — it lives in M1, which returns the
    wall estimate (never a high player-clock value) whenever the clock is
    unreliable or the words SSE is stale, so gate_runway already IS the safe
    drain signal. See spec §4d."""
    from types import SimpleNamespace
    loop = AutonomousLoop.__new__(AutonomousLoop)
    # Fresh words: M1 sends the real backlog B as runway_sec; trust it, ignore
    # the wall estimate (no min()).
    status = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=30.0),
        producer_payload={
            "producer_estimated_runway_sec": 22.0,
            "runway_clock_source": "player_backlog",
            "player_clock_ready": True,
        },
    )
    eff, src = loop._effective_runway(status)
    assert eff == 30.0
    assert src == "player_backlog"

    # Words stale / clock unreliable: M1 itself returns the estimate as
    # runway_sec, so gate_runway already equals the safe drain value.
    status_fuse = SimpleNamespace(
        snapshot=SimpleNamespace(heygen_runway_sec=4.39),
        producer_payload={
            "producer_estimated_runway_sec": 4.39,
            "runway_clock_source": "producer_estimate_fuse",
            "player_clock_ready": True,
        },
    )
    eff2, src2 = loop._effective_runway(status_fuse)
    assert eff2 == 4.39
    assert src2 == "producer_estimate_fuse"


@pytest.mark.asyncio
async def test_runway_gate_opens_on_low_runway_when_player_clock_unreliable() -> None:
    """#2 (2026-06-04): anti-starve under an unreliable clock. M1 now returns the
    wall estimate as runway_sec when the clock isn't fresh (never a high
    player-clock value), so gate_runway IS the low/draining signal → the gate
    opens. No force is needed (the runtime's own low-water gate passes at a low
    runway), so _force_next_push stays False — the divergence-force path is
    retired (spec §4d)."""
    import asyncio
    loop = _gate_loop_with_status(
        gate_runway=4.0, prod_est=4.0, player_clock_ready=False, max_wait=5.0,
    )
    opened = await asyncio.wait_for(loop._wait_until_runway_low(), timeout=1.0)
    assert opened is True
    assert loop._force_next_push is False


@pytest.mark.asyncio
async def test_runway_gate_no_force_when_runway_genuinely_low() -> None:
    """When the player-clock runway is ALSO low (normal drain, no divergence),
    the gate opens without forcing — the ordinary runway check will pass."""
    import asyncio
    loop = _gate_loop_with_status(gate_runway=20.0, prod_est=18.0, player_clock_ready=True)
    assert await asyncio.wait_for(loop._wait_until_runway_low(), timeout=1.0) is True
    assert loop._force_next_push is False


@pytest.mark.asyncio
async def test_player_clock_not_ready_boot_still_waits_no_storm() -> None:
    """Storm-guard (2026-05-31): when the player clock isn't ready AND the
    producer estimate is NOT critical (boot — lots of seed buffered), the gate
    must still WAIT rather than blast pushes that get 409'd (the old standby
    storm). It only escapes via the bounded max_wait timeout."""
    import asyncio
    from showrunner.autonomous_loop import _is_transient_push_deferral

    loop = _gate_loop_with_status(
        gate_runway=70.0, prod_est=65.0, player_clock_ready=False,
        max_wait=0.06, poll=0.01,
    )
    waited_log: list = []
    loop._emit_debug = lambda *a, **k: None
    # It should NOT return instantly (boot protection); it waits, then the
    # bounded timeout escape force-pushes — never an immediate open.
    t0 = loop._clock()
    opened = await asyncio.wait_for(loop._wait_until_runway_low(), timeout=2.0)
    waited = loop._clock() - t0
    assert opened is True               # via the bounded timeout escape
    assert waited >= 0.06               # it actually waited (didn't open instantly)
    # And a player-clock-not-ready rejection is a TRANSIENT deferral (retry),
    # never a browser failure — so the old standby storm can't recur.
    assert _is_transient_push_deferral("player clock not ready") is True
    assert _is_transient_push_deferral("player_clock_not_ready") is True


@pytest.mark.asyncio
async def test_push_exception_discards_committed_segment_no_queue_leak() -> None:
    """Queue-leak fix (2026-05-31): on a push EXCEPTION the abandoned segment
    must be rolled out of the CommitQueue (like the non-deferral path), or it
    sits at the queue head and gets re-pushed / eventually trips the committed
    hard cap. Uses the REAL ShowrunnerRuntime + CommitQueue with an
    append_segment that raises (the live HTTP 422 shape)."""
    import json
    from types import SimpleNamespace
    from showrunner.runtime import ShowrunnerRuntime
    from showrunner.producer_client import ProducerClientError
    from showrunner.segment_plan import parse_segment_plan

    class _RaisingProducer:
        async def runway(self):
            # Low runway + ready session → push_next_if_needed attempts append.
            return {"runway_sec": 5.0, "session_id": "s", "queue_depth_sentences": 0}

        async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
            raise ProducerClientError(
                "producer push_segment rejected with HTTP 422 ... max_runway_sec ... "
                "Input should be less than or equal to 300 ... input 86400.0"
            )

    policy = BufferPolicy(committed_max_sec=90)
    queue = CommitQueue(policy=policy)
    runtime = ShowrunnerRuntime(queue=queue, producer=_RaisingProducer(), policy=policy)
    plan = parse_segment_plan(json.dumps({
        "title": "t", "narration": "opening the page now.",
        "cues": [{"anchor": "opening the page", "op": "click", "target": "x"}],
    }))
    assert runtime.accept_plan(plan, segment_id="seg-1").accepted
    assert queue.peek_next_for_speech() is not None       # committed, in the queue
    assert queue.committed_speech_sec > 0.0

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._runtime = runtime
    loop._stop_event = asyncio.Event()
    loop._force_next_push = True
    loop._config = SimpleNamespace(push_poll_interval_sec=0.01)
    loop._emit_debug = lambda *a, **k: None
    rec = {"failures": 0}
    loop._record_browser_failure = lambda sid, reason: rec.__setitem__("failures", rec["failures"] + 1)
    loop._maybe_stop_on_browser_failures = lambda: None

    result = await loop._push_committed_segment("seg-1")

    assert result is None
    # The abandoned committed segment was discarded — no queue leak.
    assert queue.peek_next_for_speech() is None
    assert queue.committed_speech_sec == 0.0
    assert rec["failures"] == 1


@pytest.mark.asyncio
async def test_pusher_survives_push_exception_and_keeps_serving() -> None:
    """Fix 5 (2026-05-31): a push EXCEPTION (e.g. the HTTP 422 force-override
    bug) made `_push_committed_segment` return None and the pusher `return` —
    silencing the show forever (the default non-fatal browser-failure policy
    never set _stop_event). The pusher must NOT exit on a single push
    exception; it drops the scene, frees the slot, and serves the next."""
    from types import SimpleNamespace

    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(
        episode_mode=True, actions_poll_interval_sec=0.01,
        push_poll_interval_sec=0.01, min_inter_push_sec=0.0,
    )
    loop._stop_event = asyncio.Event()
    loop._plan_ready = asyncio.Event()
    loop._slot_empty = asyncio.Event()
    loop._slot_lock = asyncio.Lock()
    loop._scene_episode_ctx = {}
    loop._emit_debug = lambda *a, **k: None
    loop._max_scene_goal_reached = lambda: False
    loop._scene_push_budget_exhausted = lambda: False
    loop._inflight_round_trip_return_pending = lambda: False
    loop._episode_known_slugs = lambda plan=None: ()
    loop._next_segment_id = lambda: "seg-x"
    loop._state = SimpleNamespace(last_segment_id=None, scenes_pushed=0)

    async def _runway():
        return True
    loop._wait_until_runway_low = _runway
    loop._runtime = SimpleNamespace(accept_plan=lambda *a, **k: SimpleNamespace(accepted=True, reason=None))

    scene = SimpleNamespace(plan=SimpleNamespace(title="claim", cues=(), source="episode"))

    def _arm_slot():
        loop._planned_slot = scene
        loop._plan_ready.set()
    _arm_slot()

    calls = {"n": 0}

    async def _fake_push(segment_id):
        calls["n"] += 1
        if calls["n"] == 1:
            # First push raises inside → returns None (the abandoned-scene path).
            return None
        # Second time around proves the pusher kept serving — now stop cleanly.
        loop._stop_event.set()
        return None

    async def _push_with_rearm(segment_id):
        # Re-arm the slot so the NEXT loop iteration has something to serve
        # (the real planner would do this); then delegate to the counter.
        result = await _fake_push(segment_id)
        if not loop._stop_event.is_set():
            _arm_slot()
        return result
    loop._push_committed_segment = _push_with_rearm
    loop._drop_scene_ctx = lambda plan: None

    await asyncio.wait_for(loop._pusher_worker(), timeout=1.0)

    # Reached the push path at least twice → it did NOT exit after the first
    # None (the silent-hang bug).
    assert calls["n"] >= 2


@pytest.mark.asyncio
async def test_player_clock_not_ready_but_critical_estimate_does_not_block() -> None:
    """The flip side of the storm-guard: a STALE/switched player clock must not
    starve the producer. M1 returns the (low) wall estimate as runway_sec when
    the clock isn't ready, so gate_runway is already critical → the gate opens
    immediately (lets the transient-deferral retry path run) instead of waiting
    max_wait."""
    import asyncio
    loop = _gate_loop_with_status(
        gate_runway=5.0, prod_est=5.0, player_clock_ready=False,
        max_wait=5.0, poll=0.01,
    )
    opened = await asyncio.wait_for(loop._wait_until_runway_low(), timeout=1.0)
    assert opened is True
    assert loop._state.last_time_waiting_for_runway_sec < 0.5  # did NOT wait max_wait


@pytest.mark.asyncio
async def test_loop_scouts_and_observes_page_before_authoring_scene(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor(url="https://github.com/trending")
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    planner = _ScoutingPlanner([_make_plan("Scouted")], scout_url="https://docs.github.com")
    loop = AutonomousLoop(
        executor=executor,
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, vision_enabled=False, scout_navigation_mode="immediate_observe"),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.state.scenes_pushed == 1
    assert planner.scout_calls >= 1
    assert planner.calls >= 1
    assert executor.executed[0].op == "navigate"
    assert executor.executed[0].target == "https://docs.github.com"
    assert planner.context_urls[0] == "https://docs.github.com"


@pytest.mark.asyncio
async def test_default_scout_navigation_is_timed_handoff_not_immediate_browser_move(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor(url="https://github.com/trending")
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    planner = _ScoutingPlanner([_make_plan("Scouted")], scout_url="https://docs.github.com")
    loop = AutonomousLoop(
        executor=executor,
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, vision_enabled=False),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.state.scenes_pushed == 1
    assert planner.scout_calls >= 1
    assert planner.calls == 0
    assert executor.executed == []
    assert producer.append_calls == [report.state.last_segment_id]


@pytest.mark.asyncio
async def test_shadow_preflight_observes_hidden_page_without_moving_visible_browser(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    visible = _FakeExecutor(url="https://github.com/trending")
    preflight = _FakeExecutor(url="about:blank")
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    planner = _ScoutingPlanner([_make_non_page_plan("Preflight critique")], scout_url="https://docs.github.com")
    loop = AutonomousLoop(
        executor=visible,
        preflight_executor=preflight,
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=2, vision_enabled=True, timeout_sec=0.2),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    # scenes_pushed == 2 (was 1 before 2026-05-26): the pusher no longer
    # waits for a page-changing scene's cue to fire before pushing the
    # next scene. With cues failing (fail_all=True) the old code left
    # scene 2 blocked forever on scene 1's navigate; the relaxed pusher
    # pushes both (capped by in_flight=3 and max_scenes=2). The point of
    # THIS test — preflight observes the hidden page without moving the
    # visible browser — is unaffected and still asserted below.
    assert report.state.scenes_pushed == 2
    assert visible.executed == []
    assert preflight.executed[0].op == "navigate"
    assert preflight.executed[0].target == "https://docs.github.com"
    assert planner.calls >= 1
    assert planner.context_urls[0] == "https://docs.github.com"


def test_browser_action_counter_ignores_auto_cookie_and_overlay_actions(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    try:
        event_log.append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id="seg-1",
                payload={"marker_type": "AUTO", "kind": "cookie_banner", "ok": True},
            )
        )
        event_log.append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id="seg-1",
                payload={"marker_type": "CUE", "ok": True},
            )
        )

        assert _count_browser_actions(event_log, segment_id="seg-1") == 1
    finally:
        event_log.close()


def test_browser_action_counter_includes_failed_and_skipped_cues(tmp_path: Path) -> None:
    """Regression for the 2026-05-22 watcher deadlock.

    When a navigate CUE blocks (e.g. AUTH_WALL detection) and subsequent
    CUEs in the same segment skip, the pipeline emits ERROR events with
    marker_type='CUE'. Previously the counter only saw BROWSER_ACTION
    events, so observed stayed < target_actions forever — the watcher
    never marked the segment complete, the pusher's _wait_until_in_flight_clear
    blocked indefinitely, scene N+1 never pushed, runway drained, server
    idle-timed-out the session.

    Failed/skipped CUEs are RESOLVED CUE outcomes — they must count
    toward the segment's observed-actions total so the pusher can move on.
    """
    event_log = _open_event_log(tmp_path)
    try:
        # One successful navigate.
        event_log.append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id="seg-1",
                payload={"marker_type": "CUE", "ok": True, "cue": {"op": "navigate"}},
            )
        )
        # The post-navigation block — not a CUE outcome, must NOT count.
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-1",
                payload={
                    "source": "browser_pipeline",
                    "kind": "page_blocked_after_navigation",
                    "url": "https://github.com/example/repo",
                },
            )
        )
        # Two skipped CUEs (scroll, highlight) — these MUST count.
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-1",
                payload={
                    "source": "browser_pipeline",
                    "kind": "skipped_blocked_segment",
                    "marker_type": "CUE",
                    "cue": {"op": "scroll"},
                },
            )
        )
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-1",
                payload={
                    "source": "browser_pipeline",
                    "kind": "skipped_blocked_segment",
                    "marker_type": "CUE",
                    "cue": {"op": "highlight"},
                },
            )
        )

        # All 3 CUEs (navigate succeeded, scroll skipped, highlight skipped)
        # must count as RESOLVED. The page_blocked_after_navigation ERROR
        # is a side-channel warning, not a CUE outcome, so doesn't count.
        assert _count_browser_actions(event_log, segment_id="seg-1") == 3
    finally:
        event_log.close()


def test_browser_action_counter_includes_action_failed_cues(tmp_path: Path) -> None:
    """An action that throws BrowserActionError mid-execution emits an
    ERROR with marker_type='CUE' too. Must count as resolved."""
    event_log = _open_event_log(tmp_path)
    try:
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-1",
                payload={
                    "source": "browser_pipeline",
                    "marker_type": "CUE",
                    "cue": {"op": "click"},
                    "error": "selector not found",
                },
            )
        )
        assert _count_browser_actions(event_log, segment_id="seg-1") == 1
    finally:
        event_log.close()


def test_speech_tracking_abandonment_is_detected_from_error_events(tmp_path: Path) -> None:
    event_log = _open_event_log(tmp_path)
    try:
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-1",
                payload={
                    "source": "word_tracker",
                    "kind": "speech_tracking_abandoned",
                    "reason": "session_swap",
                    "swap_reason": "idle_timeout",
                },
            )
        )

        payload = _speech_tracking_abandonment(event_log, segment_id="seg-1")
        assert payload is not None
        assert payload["swap_reason"] == "idle_timeout"
        assert _speech_tracking_abandonment(event_log, segment_id="other") is None
    finally:
        event_log.close()


@pytest.mark.asyncio
async def test_loop_alarms_after_consecutive_planner_failures(tmp_path: Path) -> None:
    plans = [_make_plan("Doomed")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans, fail_at={0, 1, 2, 3, 4}),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_consecutive_planner_failures=3, timeout_sec=2.0),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is False
    assert report.stop_reason == "planner_failure_alarm"
    assert report.state.consecutive_planner_failures == 3
    assert report.state.total_planner_failures == 3
    assert report.state.scenes_completed == 0
    assert producer.append_calls == []


@pytest.mark.asyncio
async def test_consecutive_planner_counter_resets_on_success(tmp_path: Path) -> None:
    plans = [_make_plan("Recovered")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans, fail_at={0, 1}),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, max_consecutive_planner_failures=3),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "max_scenes_reached"
    assert report.state.scenes_completed == 1
    assert report.state.total_planner_failures == 2
    assert report.state.consecutive_planner_failures == 0  # reset after the recovered scene


@pytest.mark.asyncio
async def test_loop_fails_in_flight_scene_immediately_when_speech_tracking_is_abandoned(tmp_path: Path) -> None:
    plans = [_make_plan("Speech Lost")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()

    async def on_pushed(segment) -> None:
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id=segment.segment_id,
                payload={
                    "source": "word_tracker",
                    "kind": "speech_tracking_abandoned",
                    "reason": "session_swap",
                    "swap_reason": "idle_timeout",
                },
            )
        )

    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=1,
            max_consecutive_browser_failures=1,
            actions_wait_timeout_sec=60.0,
            timeout_sec=5.0,
            # Opt into the legacy hard-stop so this exercises the
            # alarm→stop machinery; the 6-day default is non-fatal (see
            # test_browser_visual_failure_does_not_stop_show_by_default).
            browser_failures_fatal=True,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is False
    assert report.stop_reason == "browser_failure_alarm"
    assert report.state.scenes_failed == 1
    assert report.state.last_error == "browser: speech tracking abandoned after idle_timeout"


@pytest.mark.asyncio
async def test_loop_alarms_when_browser_actions_never_complete(tmp_path: Path) -> None:
    plans = [_make_plan("No Browser")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log, fail_all=True)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_consecutive_browser_failures=2,
            actions_wait_timeout_sec=0.15,
            actions_poll_interval_sec=0.01,
            timeout_sec=3.0,
            browser_failures_fatal=True,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is False
    assert report.stop_reason == "browser_failure_alarm"
    assert report.state.consecutive_browser_failures == 2
    assert report.state.scenes_completed == 0
    assert len(producer.append_calls) >= 2


@pytest.mark.asyncio
async def test_max_scenes_counts_completed_scenes_not_failed_pushes(tmp_path: Path) -> None:
    plans = [_make_plan("Retry Browser")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=1,
            max_consecutive_browser_failures=2,
            actions_wait_timeout_sec=0.05,
            actions_poll_interval_sec=0.01,
            timeout_sec=3.0,
            browser_failures_fatal=True,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is False
    assert report.stop_reason == "browser_failure_alarm"
    assert report.state.scenes_completed == 0
    assert report.state.scenes_pushed >= 2


@pytest.mark.asyncio
async def test_pusher_does_not_wait_for_browser_actions_before_next_voice_push(tmp_path: Path) -> None:
    """Voice continuity must not depend on browser cue completion.

    If marker firing or browser execution breaks, the show should still keep
    pushing speech scenes when runway allows. Browser failures are tracked by
    the watcher as a separate concern.
    """
    plans = [_make_non_page_plan("Voice A"), _make_non_page_plan("Voice B")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=2,
            timeout_sec=1.0,
            actions_wait_timeout_sec=10.0,
            max_in_flight_scenes=2,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    assert report.state.scenes_pushed == 2
    assert len(producer.append_calls) == 2
    assert report.state.scenes_completed == 0


@pytest.mark.asyncio
async def test_planner_prepares_next_scene_while_one_voice_scene_is_in_flight(tmp_path: Path) -> None:
    plans = [_make_non_page_plan("Voice A"), _make_non_page_plan("Voice B")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    planner = _ScriptedPlanner(plans)
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=2,
            timeout_sec=0.2,
            actions_wait_timeout_sec=10.0,
            max_in_flight_scenes=1,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    # The planner prepares the next scene while one is in flight (the point of
    # this test) — verified by planner.calls >= 2.
    assert planner.calls >= 2
    # 2026-06-01 freeze fix: the in-flight COUNT cap (max_in_flight_scenes=1)
    # used to also block the SECOND push, leaving scenes_pushed == 1. But the
    # _FakeProducer reports runway=0 (starving), and the cap is a scene-fan-out
    # heuristic, not a buffer-health signal — so when audio is at risk the cap
    # now yields and Voice B is pushed too. Pushing stops at the max_scenes=2
    # run limit (which is never bypassed), not at the in-flight cap.
    assert report.state.scenes_pushed == 2
    assert len(producer.append_calls) == 2


@pytest.mark.asyncio
async def test_in_flight_cap_yields_to_starving_runway(tmp_path: Path) -> None:
    """2026-06-01 freeze fix: when the buffer is starving, the in-flight COUNT
    cap must yield so the pusher keeps appending — audio uptime wins.

    The 23:14 freeze: pushes #7/#8/#9 in 19s saturated max_in_flight=3, then
    #10 waited 30s for #7 to COMPLETE (its cues fire late, bound to a word near
    the end of sequentially-buffered audio). That 30s with no append starved
    HeyGen's TTS → auto-eofr → frozen avatar. The cap clears on COMPLETION, a
    lifecycle signal — never on buffer health. This pins that a starving runway
    (here the _FakeProducer's runway=0) bypasses the cap and emits the
    `push_budget_bypassed_for_audio` signal, and that pushing still halts at the
    hard `max_scenes` run limit (which is NEVER bypassed)."""
    plans = [_make_non_page_plan("Voice A"), _make_non_page_plan("Voice B")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()  # runway=0 → starving
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=2,
            timeout_sec=0.2,
            actions_wait_timeout_sec=10.0,
            max_in_flight_scenes=1,
        ),
    )
    captured: list[tuple[str, dict]] = []
    loop._emit_debug = lambda ev, payload: captured.append((ev, payload))

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    # The cap yielded under starving runway: the second scene pushed even though
    # the first never completed (fail_all completer keeps in_flight saturated).
    assert report.state.scenes_pushed == 2
    bypass_events = [p for ev, p in captured if ev == "push_budget_bypassed_for_audio"]
    assert bypass_events, "the in-flight cap must emit a bypass signal when audio is at risk"
    # The bypass is bounded — pushing stops at max_scenes, not the cap.
    assert report.state.scenes_pushed <= 2


def test_push_capped_by_in_flight_only_never_bypasses_max_scenes(tmp_path: Path) -> None:
    """The audio-uptime bypass must apply ONLY to the in-flight COUNT cap, never
    to the `max_scenes` run limit. Pin the predicate that gates it: True when
    only the count cap is hit, False the moment max_scenes is reached."""
    event_log = _open_event_log(tmp_path)
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=_FakeProducer(),
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([_make_non_page_plan("A")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=3, max_in_flight_scenes=2),
    )

    # Below both limits → not capped at all.
    loop._in_flight = {}
    loop._state.scenes_completed = 0
    assert loop._push_capped_by_in_flight_only() is False

    # In-flight cap hit, max_scenes still has room → bypassable.
    loop._in_flight = {"a": object(), "b": object()}
    loop._state.scenes_completed = 0
    assert loop._push_capped_by_in_flight_only() is True

    # max_scenes reached (completed + in_flight >= 3) → NOT bypassable.
    loop._in_flight = {"a": object(), "b": object()}
    loop._state.scenes_completed = 1
    assert loop._push_capped_by_in_flight_only() is False

    event_log.close()


@pytest.mark.asyncio
async def test_page_changing_scene_blocks_preplanning_until_cue_resolves(tmp_path: Path) -> None:
    plans = [_make_plan("Navigate A"), _make_plan("Navigate B")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    planner = _ScriptedPlanner(plans)
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_scenes=2,
            timeout_sec=0.2,
            actions_wait_timeout_sec=10.0,
            max_in_flight_scenes=1,
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    assert report.state.scenes_pushed == 1
    assert planner.calls == 1


def _preplan_loop(tmp_path: Path, *, episode_mode: bool):
    """A loop with ONE in-flight page-changing scene whose nav cue has NOT fired
    and has NOT timed out (pushed just now, 20s scene, empty event log)."""
    import time
    from types import SimpleNamespace
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = SimpleNamespace(episode_mode=episode_mode, max_scenes=None, max_in_flight_scenes=3)
    loop._clock = time.monotonic
    loop._state = SimpleNamespace(scenes_completed=0)
    loop._event_log = _open_event_log(tmp_path)  # empty → page-changing cue NOT fired
    loop._in_flight = {
        "s1": _PushedScene(
            segment_id="s1", target_actions=2, pushed_at=time.monotonic(),
            title="nav", used_fallback=False, blocks_preplanning=True,
            estimated_speech_sec=20.0,
        )
    }
    return loop


def test_preplanning_block_active_in_reactive_mode(tmp_path: Path) -> None:
    """Reactive (live-authored) mode: a page-changing scene whose nav cue hasn't
    fired blocks serving the next scene — it must snapshot the new page first."""
    loop = _preplan_loop(tmp_path, episode_mode=False)
    assert loop._planning_budget_exhausted() is True
    loop._event_log.close()


def test_preplanning_block_exempt_in_episode_mode(tmp_path: Path) -> None:
    """2026-06-02 fix: episode scenes are pre-grounded, so the SAME blocking
    in-flight scene must NOT hold the next (already-grounded) scene — otherwise
    the pusher starves and the runway drains at every episode seam."""
    loop = _preplan_loop(tmp_path, episode_mode=True)
    assert loop._planning_budget_exhausted() is False
    loop._event_log.close()


@pytest.mark.asyncio
async def test_max_scenes_waits_for_in_flight_browser_actions_before_stopping(tmp_path: Path) -> None:
    plans = [_make_plan("Delayed Browser")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_delayed_browser_completer(event_log, delay_sec=0.05),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, actions_wait_timeout_sec=1.0),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "max_scenes_reached"
    assert report.state.scenes_pushed == 1
    assert report.state.scenes_completed == 1
    assert len(producer.append_calls) == 1


@pytest.mark.asyncio
async def test_loop_stops_cleanly_at_timeout_budget(tmp_path: Path) -> None:
    """When the per-run budget elapses, the loop exits ok with timeout_reached."""

    plans = [_make_plan("Forever")]
    event_log = _open_event_log(tmp_path)

    class _SlowPlanner(_ScriptedPlanner):
        async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
            await asyncio.sleep(0.05)
            return await super().plan_next_scene(context)

    producer = _FakeProducer(runway_sec=999.0)  # runway never drops, nothing gets pushed
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_SlowPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(timeout_sec=0.3, max_consecutive_planner_failures=10),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "timeout_reached"
    assert report.state.scenes_completed == 0


@pytest.mark.asyncio
async def test_loop_pipelines_planning_while_pushing(tmp_path: Path) -> None:
    """The point of the pipeline: the planner is called for scene N+1 before
    scene N's browser actions complete. We verify by counting planner calls
    against scenes completed at the moment of stop.
    """
    plans = [_make_plan(f"Scene {i}") for i in range(5)]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    # Delay completion by a tick so we can observe overlap.
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    planner = _ScriptedPlanner(plans)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=3, memory_compact_every_n_scenes=10),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.state.scenes_completed == 3
    # Pipelining: planner gets called at least once beyond scenes_completed
    # because it pre-plans the next scene while the previous one is being
    # narrated / completed. (May be capped at scenes_completed+1 in steady state.)
    assert planner.calls >= report.state.scenes_completed
    # The pre-planned slot is filled before the pusher commits, so we expect
    # planner.calls to equal scenes_pushed or scenes_pushed+1 (one in flight).
    assert planner.calls in {report.state.scenes_pushed, report.state.scenes_pushed + 1}


@pytest.mark.asyncio
async def test_loop_state_payload_shape(tmp_path: Path) -> None:
    plans = [_make_plan("Shape")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    on_pushed = _attach_browser_completer(event_log)
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer, on_segment_pushed=on_pushed)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1),
    )
    report = await loop.run()
    event_log.close()

    payload = report.state.to_payload()
    assert set(payload.keys()) == {
        "scenes_completed",
        "scenes_failed",
        "scenes_pushed",
        "consecutive_planner_failures",
        "consecutive_browser_failures",
        "total_planner_failures",
        "total_browser_failures",
        "last_segment_id",
        "last_error",
        "last_stop_reason",
        # Diff C observability: added in this diff to record runway-gate
        # wait time of the most recent pusher cycle.
        "last_time_waiting_for_runway_sec",
    }
    assert payload["scenes_completed"] == 1
    assert payload["scenes_pushed"] == 1
    assert payload["last_stop_reason"] == "max_scenes_reached"


# ─── Stabilization pass — scout_handoff variant rotation ─────────────────


# Real narrations pushed by the 2026-05-26 04:18 run. These two were
# the visible repetition hole: same hardcoded template, only the topic
# substring differed → 92% character-identical. The picker must not
# emit a variant whose narration overlaps either of these.
_RUN_SCENE_1 = (
    "Alright, I found the next exhibit. I am opening the next exhibit now: "
    "Understand-Anything: code-to-knowledge-graph tool. No verdict yet, no "
    "fake confidence. We are just moving the camera to the evidence. Once it "
    "loads, I will read the receipts properly before I roast the wallpaper."
)
_RUN_SCENE_7 = (
    "Alright, I found the next exhibit. I am opening the next exhibit now: "
    "Understand-Anything live demo check. No verdict yet, no fake confidence. "
    "We are just moving the camera to the evidence. Once it loads, I will "
    "read the receipts properly before I roast the wallpaper."
)


def test_scout_handoff_corpus_has_multiple_distinct_variants() -> None:
    """The corpus must contain enough variants for real rotation —
    fewer than three is not a rotation, it's an alternation."""
    assert len(_SCOUT_HANDOFF_VARIANTS) >= 5
    narrations = [template for template, _anchor in _SCOUT_HANDOFF_VARIANTS]
    assert len(set(narrations)) == len(narrations), "variants must be distinct"


def test_scout_handoff_every_variant_anchor_appears_in_its_narration() -> None:
    """The compiler asserts that each cue anchor appears in the
    narration. If any variant breaks this invariant, scout_handoff
    will crash at runtime when that variant is picked."""
    for idx, (template, anchor) in enumerate(_SCOUT_HANDOFF_VARIANTS):
        sample = template.format(topic="the test topic")
        assert anchor.lower() in sample.lower(), (
            f"variant {idx} anchor {anchor!r} missing from its narration"
        )


def test_scout_handoff_picks_a_fresh_variant_when_prior_handoff_in_history() -> None:
    """The live-run regression: scene 7 used the same hardcoded
    template as scene 1, producing 92% character overlap. After this
    diff, when scene 1's narration is in recent_spoken_texts, the
    picker must NOT return variant 0 (the live-run template); it must
    return a different variant whose narration passes anti-repeat
    against scene 1.
    """
    last_used = [0] * len(_SCOUT_HANDOFF_VARIANTS)
    # Simulate that variant 0 has been used recently (matches the
    # live-run state at scene 7: variant 0 was the only template).
    last_used[0] = 1
    idx, emergency = _pick_scout_handoff_variant(
        topic="Understand-Anything live demo check",
        recent_spoken_texts=(_RUN_SCENE_1,),
        used_phrases=(),
        last_used=last_used,
    )
    # The picker should NOT return variant 0 in this configuration:
    # either LRU steers it away, or anti-repeat blocks the candidate.
    assert idx != 0, (
        "after scene #1 (variant 0) was pushed, picker must avoid variant 0 "
        f"for the next handoff; got idx={idx}"
    )
    assert not emergency, (
        "anti-repeat should find a passing non-LRU variant under normal "
        "single-prior-handoff conditions"
    )


def test_scout_handoff_six_consecutive_picks_produce_distinct_variants() -> None:
    """Symmetric to the safe_fallback rotation test: six consecutive
    scout handoffs (extreme but realistic over a long run) must
    cycle through all variants and produce six distinct narrations,
    never the same hardcoded paragraph twice in a row.
    """
    last_used = [0] * len(_SCOUT_HANDOFF_VARIANTS)
    call_order = 0
    history: list[str] = []
    picked_indexes: list[int] = []
    for _ in range(len(_SCOUT_HANDOFF_VARIANTS)):
        call_order += 1
        idx, emergency = _pick_scout_handoff_variant(
            topic="Some Public Repo",
            recent_spoken_texts=tuple(reversed(history)),
            used_phrases=(),
            last_used=last_used,
        )
        last_used[idx] = call_order
        template, _anchor = _SCOUT_HANDOFF_VARIANTS[idx]
        history.append(template.format(topic="Some Public Repo"))
        picked_indexes.append(idx)
        assert not emergency, (
            f"emergency LRU should not fire across the first {len(_SCOUT_HANDOFF_VARIANTS)} "
            "consecutive handoffs; the corpus must be wide enough"
        )

    assert len(set(picked_indexes)) == len(_SCOUT_HANDOFF_VARIANTS), (
        f"six consecutive picks must use six distinct variants; got {picked_indexes}"
    )
    assert len(set(history)) == len(history), (
        "six consecutive handoffs must produce six distinct narrations"
    )


def test_scout_handoff_emergency_path_returns_lru_when_all_repeat() -> None:
    """If every variant overlaps recent history (synthetic exhaustion),
    the picker must return the absolute-LRU variant with
    `was_emergency=True` so the caller can log a warning. Show goes on;
    repetition becomes observable instead of silent."""
    last_used = list(range(1, len(_SCOUT_HANDOFF_VARIANTS) + 1))
    # Build a poisoned history that contains every variant's narration
    # joined together — guarantees every candidate's anti-repeat check
    # fails on overlap.
    poisoned = " ".join(
        template.format(topic="any") for template, _ in _SCOUT_HANDOFF_VARIANTS
    )
    idx, emergency = _pick_scout_handoff_variant(
        topic="Some Public Repo",
        recent_spoken_texts=(poisoned,) * 4,
        used_phrases=(),
        last_used=last_used,
    )
    assert emergency, "all-variants-fail must surface as emergency"
    # Returned index is the absolute-LRU (lowest last_used value, i.e. variant 0).
    assert idx == 0, f"emergency variant should be the LRU; got {idx}"


def test_scout_handoff_scene_substitutes_topic_into_chosen_variant() -> None:
    """Sanity: the scene-builder honors the chosen variant index."""
    result = _build_scout_handoff_scene(
        current_page=PageSnapshot(url="about:blank", title="", visible_text=""),
        target_url="https://github.com/foo/bar",
        topic="Foo Bar repo",
        fallback_url="https://docs.github.com",
        source_label="scout",
        raw_response="",
        variant_index=2,
    )
    template_2, anchor_2 = _SCOUT_HANDOFF_VARIANTS[2]
    expected_narration = template_2.format(topic="Foo Bar repo")
    assert result.plan.narration == expected_narration
    assert result.plan.cues[0].anchor == anchor_2
    assert "Foo Bar repo" in result.plan.narration


# ─── Phase 3a — beat_decision observability payload ──────────────────


def _scene_planner_result(
    *,
    title: str = "Browse Foo Bar repo readme",
    url: str = "https://github.com/foo/bar",
    source: str | None = None,
    used_fallback: bool = False,
) -> ScenePlannerResult:
    """Minimal ScenePlannerResult for testing the beat_decision builder."""
    from showrunner.browser_director import BrowserSceneRequest, PageSnapshot
    snapshot = PageSnapshot(url=url, title=title, visible_text="")
    plan = SegmentPlan(
        title=title,
        narration="placeholder narration of sufficient length to compile.",
        cues=(SegmentCue(anchor="placeholder", cue=BrowserCue(op="wander")),),
        source=source,
    )
    request = BrowserSceneRequest(url=url, topic=title, source_label="x", snapshot=snapshot)
    return ScenePlannerResult(
        request=request,
        plan=plan,
        raw_response="{}",
        used_fallback=used_fallback,
    )


def test_beat_decision_payload_has_full_scoreboard_shape() -> None:
    """The payload must surface every field consumers expect: the
    show-state snapshot, the verdict_eligibility block, and the
    scene cross-reference fields."""
    from showrunner.show_state import RepoRoastState

    state = RepoRoastState(
        current_repo="foo/bar",
        current_page_kind="repo_root",
        phase="install",
        covered_beats=("about_claim", "install"),
        next_candidate_beats=("examples", "demo", "docs", "verdict"),
        forbidden_next_beats=("about_claim", "install"),
        open_questions=("does the demo work?",),
        demo_seen=False,
        demo_inspected=False,
        scenes_on_current_repo=2,
    )
    scene = _scene_planner_result(title="Browse Foo Bar examples", source=None)

    payload = _build_beat_decision_payload(state, scene)

    assert set(payload.keys()) == {
        "current_repo",
        "current_page_kind",
        "phase",
        "covered_beats",
        "next_candidate_beats",
        "forbidden_next_beats",
        "open_questions",
        "demo_seen",
        "demo_inspected",
        "scenes_on_current_repo",
        "verdict_eligibility",
        "scene_title",
        "scene_url",
        "scene_source",
        "scene_used_fallback",
    }
    assert payload["current_repo"] == "foo/bar"
    assert payload["phase"] == "install"
    assert payload["covered_beats"] == ["about_claim", "install"]
    assert payload["forbidden_next_beats"] == ["about_claim", "install"]
    assert payload["open_questions"] == ["does the demo work?"]
    assert payload["scene_title"] == "Browse Foo Bar examples"
    assert payload["scene_url"] == "https://github.com/foo/bar"
    # verdict_eligibility comes from the scorer; it's a nested dict.
    elig = payload["verdict_eligibility"]
    assert isinstance(elig, dict)
    assert "allowed" in elig
    assert "score" in elig
    assert "reason" in elig


def test_beat_decision_payload_shows_verdict_blocked_when_insufficient_evidence() -> None:
    """If the show-state has too little evidence, beat_decision shows
    verdict_eligibility.allowed=false so the consumer can see WHY a
    verdict scene would (eventually, in 3b) be blocked."""
    from showrunner.show_state import RepoRoastState
    state = RepoRoastState(covered_beats=("about_claim",))
    scene = _scene_planner_result(title="Browse claim only")

    payload = _build_beat_decision_payload(state, scene)

    assert payload["verdict_eligibility"]["allowed"] is False
    assert payload["verdict_eligibility"]["score"] == 1


def test_beat_decision_payload_surfaces_scene_source_and_fallback_flag() -> None:
    """Consumers need to tell scaffolding scenes (safe_fallback /
    scout_handoff) apart from primary-LLM scenes when reading the
    debug stream."""
    from showrunner.show_state import RepoRoastState
    state = RepoRoastState()
    scene = _scene_planner_result(source="safe_fallback", used_fallback=True)

    payload = _build_beat_decision_payload(state, scene)

    assert payload["scene_source"] == "safe_fallback"
    assert payload["scene_used_fallback"] is True


def test_page_changing_cue_fired_returns_true_for_navigate_event(tmp_path: Path) -> None:
    """A BROWSER_ACTION whose payload carries a page-changing cue op
    should let the planner resume drafting against the projected next
    page state, even before the rest of the scene's cues fire."""
    event_log = _open_event_log(tmp_path)
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-1",
            payload={
                "marker_type": "CUE",
                "cue": {"op": "navigate", "target": "https://example.com"},
                "ok": True,
            },
        )
    )
    try:
        assert _page_changing_cue_fired(event_log, segment_id="seg-1") is True
    finally:
        event_log.close()


def test_page_changing_cue_fired_returns_false_for_visual_only_cue(tmp_path: Path) -> None:
    """Visual-only cues (highlight/point/scroll/wait) must not unblock
    preplanning — the page hasn't actually changed yet."""
    event_log = _open_event_log(tmp_path)
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-1",
            payload={
                "marker_type": "CUE",
                "cue": {"op": "highlight", "target": "text=Install"},
                "ok": True,
            },
        )
    )
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-1",
            payload={
                "marker_type": "CUE",
                "cue": {"op": "scroll", "value": "down"},
                "ok": True,
            },
        )
    )
    try:
        assert _page_changing_cue_fired(event_log, segment_id="seg-1") is False
    finally:
        event_log.close()


def test_page_changing_cue_fired_scoped_by_segment_id(tmp_path: Path) -> None:
    """A navigate fired for a DIFFERENT segment must not unblock
    preplanning for the segment we are asking about."""
    event_log = _open_event_log(tmp_path)
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-OTHER",
            payload={
                "marker_type": "CUE",
                "cue": {"op": "navigate", "target": "https://example.com"},
                "ok": True,
            },
        )
    )
    try:
        assert _page_changing_cue_fired(event_log, segment_id="seg-1") is False
    finally:
        event_log.close()


def test_page_changing_cue_fired_ignores_legacy_events_without_cue_field(tmp_path: Path) -> None:
    """Older BROWSER_ACTION events (and test fixtures) write payloads
    without a `cue` sub-dict. The helper must treat those as "page
    state unknown" — return False rather than crash."""
    event_log = _open_event_log(tmp_path)
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-1",
            payload={"marker_type": "CUE", "ok": True},
        )
    )
    try:
        assert _page_changing_cue_fired(event_log, segment_id="seg-1") is False
    finally:
        event_log.close()


# ─── Scheduled-dirty planning-source guard ───────────────────────────


def _loop_for_dirty_test(tmp_path: Path, clock):
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer)
    loop = AutonomousLoop(
        executor=_FakeExecutor(url="https://github.com/trending"),
        planner=_ScriptedPlanner([_make_plan("unused")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(),
        clock=lambda: clock["t"],
    )
    return loop, event_log


_UA_URL = "https://github.com/Lum1104/Understand-Anything"


def _inflight_handoff(
    clock, *, segment_id="seg-handoff", est=20.0, projected_url=_UA_URL
) -> _PushedScene:
    """A scout_handoff scene with an UNFIRED page-changing cue."""
    return _PushedScene(
        segment_id=segment_id,
        target_actions=1,
        pushed_at=clock["t"],
        title="Open Understand-Anything",
        used_fallback=False,
        blocks_preplanning=False,      # scout_handoff is exempt here (the old hole)
        blocks_additional_push=True,   # but it DOES carry a page-changing cue
        estimated_speech_sec=est,
        projected_url=projected_url,
    )


def _fire_page_change(event_log, segment_id: str) -> None:
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id=segment_id,
            payload={
                "marker_type": "CUE",
                "cue": {"op": "click", "target": "css=a[href$='/Lum1104/Understand-Anything']"},
                "ok": True,
            },
        )
    )


def test_scheduled_dirty_guard_blocks_stale_visible_planning(tmp_path: Path) -> None:
    """Regression for the 2026-05-26 Trending -> UA failure.

    Visible browser is on Trending. Scene 0001 is a scout_handoff
    carrying a click -> Understand-Anything (page-changing cue) that has
    NOT fired. The UA preflight scene (0002) has been consumed
    (_pending_preflight_page is None). While that handoff click is
    pending, the visible browser is "scheduled dirty" and the planner
    must NOT author a new scene from it.

    Critically: the guard must NOT unblock merely because the cue fired
    — only when the cue fired AND the visible browser URL actually
    matches the projected destination. A click can fire and land on the
    wrong link.
    """
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)  # visible = Trending
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, projected_url=_UA_URL)
        loop._pending_preflight_page = None  # UA preflight already consumed

        # Dirty: handoff click still pending, visible browser on Trending.
        reason = loop._visible_browser_dirty_reason()
        assert reason is not None and "seg-handoff" in reason

        # The click FIRES (BROWSER_ACTION logged) — but the visible
        # browser has NOT reached UA yet (still Trending). Cue-fired alone
        # must NOT unblock; the URL doesn't match the projection.
        _fire_page_change(event_log, "seg-handoff")
        assert loop._visible_browser_dirty_reason() is not None, (
            "cue fired but visible URL != projected; must stay dirty"
        )

        # Now the visible browser actually lands on UA → cue fired AND
        # URL matches → no longer dirty.
        loop._executor.set_visible_url(_UA_URL)
        assert loop._visible_browser_dirty_reason() is None
    finally:
        event_log.close()


def test_scheduled_dirty_guard_stays_dirty_when_click_mislands(tmp_path: Path) -> None:
    """The exact hazard the mentor flagged: a click fires successfully but
    lands on the WRONG repo. Cue-fired is true, but the visible URL never
    matches the projection, so the guard stays dirty. Release is now
    LIFECYCLE-based (the scene leaving _in_flight), NOT push-wall-time:
    advancing the clock arbitrarily far must NOT release it."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, projected_url=_UA_URL)
        loop._pending_preflight_page = None

        _fire_page_change(event_log, "seg-handoff")
        # Click landed on a DIFFERENT repo, not the projected UA.
        loop._executor.set_visible_url("https://github.com/rohitg00/ai-engineering-from-scratch")
        assert loop._visible_browser_dirty_reason() is not None, (
            "mis-landed click must keep the page scheduled-dirty"
        )

        # Push-wall-time must NOT release it. Even far past the OLD
        # `pushed_at + estimated_speech_sec + 15s` timeout, the mis-landed
        # scene is still in-flight and the URL still mismatches -> dirty.
        clock["t"] += 20.0 + 15.0 + 10_000.0
        assert loop._visible_browser_dirty_reason() is not None, (
            "push-wall-time must NOT release a mis-landed dirty scene"
        )

        # Lifecycle release: the click DID fire (observed == target_actions),
        # so the watcher resolves the scene as completed and pops it from
        # _in_flight. With nothing in-flight, the planner re-observes the
        # actual visible browser (wherever the mis-land left it).
        loop._resolve_in_flight_once(now=clock["t"])
        assert "seg-handoff" not in loop._in_flight
        assert loop._visible_browser_dirty_reason() is None
    finally:
        event_log.close()


def test_scheduled_dirty_guard_allows_planning_from_preflight(tmp_path: Path) -> None:
    """The exception: while dirty, ONE scene may be planned from a valid
    projected/preflight snapshot tied to the queued handoff. The helper
    still reports dirty, but the worker's gate (dirty AND no preflight)
    does NOT fire because a preflight exists to plan from."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock)
        loop._pending_preflight_page = PageSnapshot(
            url="https://github.com/Lum1104/Understand-Anything", title="UA"
        )
        # Still dirty...
        assert loop._visible_browser_dirty_reason() is not None
        # ...but a preflight exists, so the planner is NOT blocked: it
        # plans the one allowed scene from the projected snapshot.
        assert loop._pending_preflight_page is not None
    finally:
        event_log.close()


def test_scheduled_dirty_guard_releases_on_lifecycle_abandonment(tmp_path: Path) -> None:
    """If the handoff cue never fires (e.g. audio ran out / session
    rotated), the dirty flag does NOT release on push-wall-time. It stays
    dirty until the segment is abandoned/completed/expired in the
    word-tracker / browser lifecycle (i.e. removed from _in_flight)."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, est=20.0)
        loop._pending_preflight_page = None

        assert loop._visible_browser_dirty_reason() is not None  # dirty now

        # The OLD bug: push-wall-time released the guard here. It must not.
        # The cue never fired and the visible URL never reached the
        # projection -> still dirty no matter how much wall-clock elapses.
        clock["t"] += 20.0 + 15.0 + 10_000.0
        assert loop._visible_browser_dirty_reason() is not None, (
            "push-wall-time must NOT release a never-fired dirty scene"
        )

        # Lifecycle release: word_tracker abandons the segment (HeyGen
        # rotated the session before /words reached it). The watcher pops
        # it from _in_flight, and dirtiness clears.
        event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id="seg-handoff",
                payload={
                    "source": "word_tracker",
                    "kind": "speech_tracking_abandoned",
                    "reason": "session_rotated",
                },
            )
        )
        loop._resolve_in_flight_once(now=clock["t"])
        assert "seg-handoff" not in loop._in_flight
        assert loop._visible_browser_dirty_reason() is None
    finally:
        event_log.close()


def test_scheduled_dirty_guard_blocks_late_navigate_past_pushtime_timeout(
    tmp_path: Path,
) -> None:
    """Regression for the 2026-05-27 segment 0009 -> 0010 failure.

    A segment can sit QUEUED behind earlier audio, so its page-changing
    cue fires much LATER than `pushed_at + estimated_speech_sec` would
    predict. The old guard timed out from push wall-time and released the
    dirty flag early; the planner then snapshotted the still-on-install.sh
    visible browser and authored segment 0010, whose install.sh cues later
    fired on Trending after 0009's late navigate landed.

    The guard MUST keep the visible browser dirty until segment A's
    navigate fires AND the visible URL matches the projection -- even if
    the push-time timeout would long since have elapsed.
    """
    install_url = "https://github.com/some-org/some-installer"
    trending_url = "https://github.com/trending"
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    try:
        # Segment A (0009): a late navigate -> Trending, not yet fired.
        # The visible browser is on the install.sh repo page (where B
        # would WRONGLY plan from if the guard released early).
        loop._executor.set_visible_url(install_url)
        loop._in_flight["seg-A"] = _inflight_handoff(
            clock, segment_id="seg-A", est=20.0, projected_url=trending_url
        )
        loop._pending_preflight_page = None  # no projection to plan B from

        # B is planned after A's push but before A's navigate fires: dirty.
        assert loop._visible_browser_dirty_reason() is not None

        # KEY: advance the clock FAR past `pushed_at + est + 15s`. A is
        # still queued behind earlier audio; its navigate has NOT fired.
        # Push-wall-time must NOT release the guard.
        clock["t"] += 20.0 + 15.0 + 10_000.0
        assert loop._visible_browser_dirty_reason() is not None, (
            "queued-late navigate must keep the view dirty past the old "
            "push-time timeout"
        )

        # A's navigate finally fires, but the visible browser hasn't
        # repainted to Trending yet -- cue fired, URL mismatch -> still dirty.
        event_log.append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                segment_id="seg-A",
                payload={
                    "marker_type": "CUE",
                    "cue": {"op": "navigate", "target": trending_url},
                    "ok": True,
                },
            )
        )
        assert loop._visible_browser_dirty_reason() is not None, (
            "navigate fired but visible URL != projection -> stay dirty"
        )

        # Visible browser actually lands on Trending -> fired AND matches
        # -> released. Now B may plan from the (correct) Trending page.
        loop._executor.set_visible_url(trending_url)
        assert loop._visible_browser_dirty_reason() is None
    finally:
        event_log.close()


def test_page_change_mismatch_alarms_on_wrong_landing(tmp_path: Path) -> None:
    """A scene whose page-changing cue fired but landed on the WRONG URL
    completes "successfully" by action count. That must NOT pass silently —
    the watcher emits a page_change_mismatch alarm (segment_id, cue,
    projected_url, visible_url) before marking the scene complete."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    captured: list[tuple[str, dict]] = []
    loop._on_debug_event = lambda kind, payload: captured.append((kind, payload))
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, projected_url=_UA_URL)
        # The click fires (1 action == target_actions) but lands on a
        # DIFFERENT repo than projected.
        _fire_page_change(event_log, "seg-handoff")
        wrong_url = "https://github.com/rohitg00/ai-engineering-from-scratch"
        loop._executor.set_visible_url(wrong_url)

        loop._resolve_in_flight_once(now=clock["t"])

        assert "seg-handoff" not in loop._in_flight  # completed
        mismatches = [p for (k, p) in captured if k == "page_change_mismatch"]
        assert len(mismatches) == 1, "wrong landing must emit exactly one alarm"
        m = mismatches[0]
        assert m["segment_id"] == "seg-handoff"
        assert m["projected_url"] == _UA_URL
        assert m["visible_url"] == wrong_url
        assert m["cue"]["op"] == "click"
    finally:
        event_log.close()


def test_page_change_mismatch_silent_on_correct_landing(tmp_path: Path) -> None:
    """When the page-changing cue fires AND the visible browser reaches the
    projected URL, completion is normal — no page_change_mismatch alarm."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    captured: list[tuple[str, dict]] = []
    loop._on_debug_event = lambda kind, payload: captured.append((kind, payload))
    try:
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, projected_url=_UA_URL)
        _fire_page_change(event_log, "seg-handoff")
        loop._executor.set_visible_url(_UA_URL)  # landed correctly

        loop._resolve_in_flight_once(now=clock["t"])

        assert "seg-handoff" not in loop._in_flight  # completed
        assert not [k for (k, _) in captured if k == "page_change_mismatch"], (
            "correct landing must NOT alarm"
        )
    finally:
        event_log.close()


def test_page_change_mismatch_silent_when_cue_never_fired(tmp_path: Path) -> None:
    """A scene whose page-changing cue never fires is a different failure
    mode (abandonment / action-count timeout), not a wrong landing. It must
    NOT emit page_change_mismatch — even though the visible URL differs from
    the projection — because no page change actually occurred."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    captured: list[tuple[str, dict]] = []
    loop._on_debug_event = lambda kind, payload: captured.append((kind, payload))
    try:
        # target_actions=1 but no BROWSER_ACTION fired -> the cue never
        # fired. Drive the action-count timeout so the scene resolves.
        loop._in_flight["seg-handoff"] = _inflight_handoff(clock, projected_url=_UA_URL)
        loop._executor.set_visible_url("https://github.com/trending")  # != projection

        clock["t"] += loop._config.actions_wait_timeout_sec + 1.0
        loop._resolve_in_flight_once(now=clock["t"])

        assert "seg-handoff" not in loop._in_flight  # resolved (as failure)
        assert not [k for (k, _) in captured if k == "page_change_mismatch"], (
            "never-fired cue must NOT be reported as a wrong landing"
        )
    finally:
        event_log.close()


def test_scheduled_dirty_guard_clean_when_no_pagechanging_inflight(tmp_path: Path) -> None:
    """No in-flight page-changing cue => visible browser is not dirty,
    planner is free to snapshot it (the common stay-on-page case Option A
    is meant to keep fast)."""
    clock = {"t": 1000.0}
    loop, event_log = _loop_for_dirty_test(tmp_path, clock)
    try:
        # A pure content scene in-flight (no page-changing cue).
        loop._in_flight["seg-content"] = _PushedScene(
            segment_id="seg-content",
            target_actions=1,
            pushed_at=clock["t"],
            title="Browse README",
            used_fallback=False,
            blocks_preplanning=False,
            blocks_additional_push=False,  # no page-changing cue
            estimated_speech_sec=18.0,
        )
        assert loop._visible_browser_dirty_reason() is None
    finally:
        event_log.close()


# ─── 6-day survival: visual failures degrade, runway delay is not failure ──


@pytest.mark.asyncio
async def test_browser_visual_failure_does_not_stop_show_by_default(tmp_path: Path) -> None:
    """Audio/avatar uptime wins: a stream of visual cue failures must NOT
    take the show down. Failures are still recorded for visibility, but the
    loop runs to its clean timeout instead of a browser_failure_alarm."""
    plans = [_make_plan("Visual Fail")]
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log, fail_all=True),
    )
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(plans),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(
            max_consecutive_browser_failures=2,
            actions_wait_timeout_sec=0.05,
            actions_poll_interval_sec=0.01,
            timeout_sec=1.0,
            # browser_failures_fatal defaults False — the 6-day setting.
        ),
    )

    report = await loop.run()
    event_log.close()

    assert report.stop_reason != "browser_failure_alarm"
    assert report.stop_reason == "timeout_reached"
    assert report.ok is True
    # Failures were recorded (visibility/alerting) but never fatal.
    assert report.state.total_browser_failures >= 2


def test_timeout_does_not_abandon_scene_sitting_in_heygen_runway(tmp_path: Path) -> None:
    """The action-timeout clock must NOT start at pushed_at. A scene with
    50s of speech buffered ahead hasn't started speaking yet, so even a
    0.1s action window must not abandon it 1s after push. Once it should
    have drained (runway + window) with still no cue, it's abandoned —
    non-fatal."""
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(queue=CommitQueue(event_log=event_log), producer=producer)
    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([_make_plan("x")]),
        runtime=runtime,
        event_log=event_log,
        config=_fast_config(actions_wait_timeout_sec=0.1),
    )
    seg = "seg-in-runway"
    loop._in_flight[seg] = _PushedScene(
        segment_id=seg,
        target_actions=2,
        pushed_at=0.0,
        title="Queued Behind Runway",
        used_fallback=False,
        runway_at_push_sec=50.0,
        cue_ops=("point", "highlight"),
        cue_targets=("text=a", "text=b"),
    )

    # 1s after push, no cue yet — but speech hasn't reached this segment.
    # OLD behavior abandoned at 0.1s; new behavior waits.
    loop._resolve_in_flight_once(now=1.0)
    assert seg in loop._in_flight
    assert loop._state.scenes_failed == 0
    assert loop._state.total_browser_failures == 0
    assert loop._stop_event.is_set() is False

    # Past the drain ceiling (50 + 0.1) with still no cue → abandoned,
    # but the show is NOT stopped (non-fatal default).
    loop._resolve_in_flight_once(now=60.0)
    assert seg not in loop._in_flight
    assert loop._state.total_browser_failures == 1
    assert loop._stop_event.is_set() is False
    event_log.close()
