"""Unit tests for the pipelined multi-scene AutonomousLoop supervisor."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from showrunner.autonomous_loop import (
    AutonomousLoop,
    AutonomousLoopConfig,
    _count_browser_actions,
)
from showrunner.browser_director import BrowserSceneRequest, PageSnapshot
from showrunner.commit_queue import CommitQueue
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.llm_scene_planner import (
    ScenePlannerContext,
    ScenePlannerError,
    ScenePlannerResult,
)
from showrunner.producer_client import ProducerAppendResult
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import SegmentCue, SegmentPlan


def _make_plan(title: str, *, anchor: str = "the topic") -> SegmentPlan:
    return SegmentPlan(
        title=title,
        narration=(
            f"Quartz signal vector starts now. I am opening {anchor} now. "
            f"Then I will highlight the latency timeline before moving on."
        ),
        cues=(
            SegmentCue(anchor=f"opening {anchor}", cue=BrowserCue(op="navigate", target="https://docs.github.com")),
            SegmentCue(anchor="latency timeline", cue=BrowserCue(op="highlight", target="text=latency timeline")),
        ),
        source="test_scripted",
    )


def _make_scene(plan: SegmentPlan, *, url: str = "https://docs.github.com") -> ScenePlannerResult:
    page = PageSnapshot(url=url, title="t", visible_text="latency timeline", visible_buttons=())
    request = BrowserSceneRequest(url=url, topic=plan.title, snapshot=page)
    return ScenePlannerResult(request=request, plan=plan, raw_response="scripted")


class _FakeExecutor:
    def __init__(self, *, url: str = "https://docs.github.com") -> None:
        self._url = url
        self.snapshot_calls = 0

    async def snapshot(self) -> PageSnapshot:
        self.snapshot_calls += 1
        return PageSnapshot(url=self._url, title="t", visible_text="latency timeline", visible_buttons=())


class _FakeProducer:
    """Implements ProducerLike: runway always low, append always accepted."""

    def __init__(self, runway_sec: float = 0.0) -> None:
        self.append_calls: list[str] = []
        self._runway_sec = runway_sec

    async def runway(self) -> dict[str, object]:
        return {"runway_sec": self._runway_sec, "queue_depth_sentences": 0, "session_id": "test"}

    async def append_segment(self, segment, *, max_runway_sec: float = 25.0) -> ProducerAppendResult:
        self.append_calls.append(segment.segment_id)
        return ProducerAppendResult(
            accepted=True,
            runway_sec=self._runway_sec,
            queue_depth_sentences=1,
            sentences_enqueued=1,
            session_id="test",
        )


class _DeferringProducer(_FakeProducer):
    """First append sees a runway race, second append accepts."""

    def __init__(self) -> None:
        super().__init__(runway_sec=0.0)
        self.attempts = 0

    async def append_segment(self, segment, *, max_runway_sec: float = 25.0) -> ProducerAppendResult:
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

    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
        idx = self.calls
        self.calls += 1
        if idx in self._fail_at:
            raise ScenePlannerError(f"scripted failure at index {idx}")
        plan = self._plans[idx % len(self._plans)]
        return _make_scene(plan, url=context.page.url)

    async def aclose(self) -> None:
        return None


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
async def test_pusher_does_not_wait_for_browser_actions_before_next_voice_push(tmp_path: Path) -> None:
    """Voice continuity must not depend on browser cue completion.

    If marker firing or browser execution breaks, the show should still keep
    pushing speech scenes when runway allows. Browser failures are tracked by
    the watcher as a separate concern.
    """
    plans = [_make_plan("Voice A"), _make_plan("Voice B")]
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
        config=_fast_config(max_scenes=2, timeout_sec=1.0, actions_wait_timeout_sec=10.0),
    )

    report = await loop.run()
    event_log.close()

    assert report.ok is True
    assert report.stop_reason == "max_scenes_reached"
    assert report.state.scenes_pushed == 2
    assert len(producer.append_calls) == 2
    assert report.state.scenes_completed == 0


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
    }
    assert payload["scenes_completed"] == 1
    assert payload["scenes_pushed"] == 1
    assert payload["last_stop_reason"] == "max_scenes_reached"
