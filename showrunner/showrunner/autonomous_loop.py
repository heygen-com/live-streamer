"""Multi-scene supervisor for the autonomous browser-streamer loop.

Single scenes are proven against real canary: plan -> commit -> push when
runway is low -> watch browser actions fire on spoken-word timestamps.

This module pipelines those single-scene cycles into a 24/7-capable loop.

The architecture is three concurrent workers driven by an asyncio.Event
state machine:

    +----------+   slot_empty      +----------+   plan_ready
    |          | ----------------> |          | --------------> commits to
    | planner  |   ScenePlannerResult         |    runtime + waits on runway,
    |  worker  | <-----------------|  pusher  |   then pushes and triggers
    |          |   slot_empty      |  worker  |   slot_empty for next plan
    +----------+                   +----------+

A `watcher` worker counts BROWSER_ACTION events per pushed segment and
records SEGMENT_COMPLETED / browser-failure transitions. The main `run()`
coroutine watches the budget (max_scenes / timeout_sec) and the alarm
counters; it does not touch per-scene state.

Why pipeline: the sequential version had ~15s of dead air between scenes
while it waited for browser actions, then snapshot, then LLM call. HeyGen's
runway hit zero and the avatar visibly froze. Pipelined planning keeps the
next plan ready before the runway gate fires, so the avatar transitions
mid-thought instead of going silent.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from .browser_executor import BrowserExecutor
from .event_log import EventLog
from .events import EventType, StreamEvent
from .llm_scene_planner import ScenePlannerContext, ScenePlannerError, ScenePlannerResult
from .memory import PromptMemory, compact_memory
from .runtime import PushResult, RuntimeStatus, ShowrunnerRuntime


logger = logging.getLogger(__name__)


class _PlannerLike(Protocol):
    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class AutonomousLoopConfig:
    """Caps and thresholds for the multi-scene loop.

    `max_scenes` and `timeout_sec` are clean budgets; the loop stops cleanly
    when either is reached. The failure thresholds are alarm-grade: hitting
    `max_consecutive_*_failures` is the signal that something is wrong and
    we should stop rather than burn budget on retries.

    `heygen_push_below_sec` is the voice runway gate the pusher worker watches.
    Below this value, the pre-planned scene gets committed and pushed to
    HeyGen. Browser action completion does not gate voice pushes.
    """

    max_scenes: int | None = None
    timeout_sec: float | None = None
    fallback_url: str = "https://docs.github.com"
    show_goal: str = (
        "Make the browser feel like a live operator while staying safe and truthful."
    )
    durable_rules: str = (
        "Never bypass CAPTCHA, login, payment, or social posting flows."
    )
    heygen_push_below_sec: float = 20.0
    push_poll_interval_sec: float = 1.0
    actions_wait_timeout_sec: float = 120.0
    actions_poll_interval_sec: float = 0.5
    main_tick_interval_sec: float = 0.25
    memory_compact_every_n_scenes: int = 3
    max_consecutive_planner_failures: int = 3
    max_consecutive_browser_failures: int = 3
    planner_retry_backoff_sec: float = 2.0
    recently_visited_window: int = 8
    vision_enabled: bool = True


@dataclass
class AutonomousLoopState:
    """Live counters the loop tracks for health and stop conditions."""

    scenes_completed: int = 0
    scenes_failed: int = 0
    scenes_pushed: int = 0
    consecutive_planner_failures: int = 0
    consecutive_browser_failures: int = 0
    total_planner_failures: int = 0
    total_browser_failures: int = 0
    last_segment_id: str | None = None
    last_error: str | None = None
    last_stop_reason: str | None = None

    def to_payload(self) -> dict[str, object]:
        return {
            "scenes_completed": self.scenes_completed,
            "scenes_failed": self.scenes_failed,
            "scenes_pushed": self.scenes_pushed,
            "consecutive_planner_failures": self.consecutive_planner_failures,
            "consecutive_browser_failures": self.consecutive_browser_failures,
            "total_planner_failures": self.total_planner_failures,
            "total_browser_failures": self.total_browser_failures,
            "last_segment_id": self.last_segment_id,
            "last_error": self.last_error,
            "last_stop_reason": self.last_stop_reason,
        }


@dataclass(frozen=True)
class AutonomousLoopReport:
    ok: bool
    stop_reason: str
    state: AutonomousLoopState
    runtime_status: RuntimeStatus | None
    memory_recent: str
    elapsed_sec: float


@dataclass
class _PushedScene:
    segment_id: str
    target_actions: int
    pushed_at: float
    title: str
    used_fallback: bool


class AutonomousLoop:
    """Pipelined plan/push/watch supervisor.

    The planner runs in the background and refills a single pre-planned
    slot whenever it empties. The pusher watches HeyGen runway and commits
    the pre-planned scene the moment runway drops below the push gate.
    The watcher counts browser actions per pushed segment and records
    completion. The main `run()` loop only enforces budget and alarms.
    """

    def __init__(
        self,
        *,
        executor: BrowserExecutor,
        planner: _PlannerLike,
        runtime: ShowrunnerRuntime,
        event_log: EventLog,
        config: AutonomousLoopConfig = AutonomousLoopConfig(),
        clock: Callable[[], float] = time.monotonic,
    ):
        self._executor = executor
        self._planner = planner
        self._runtime = runtime
        self._event_log = event_log
        self._config = config
        self._clock = clock
        self._state = AutonomousLoopState()
        self._latest_runtime_status: RuntimeStatus | None = None
        self._latest_memory: PromptMemory | None = None
        self._stop_event = asyncio.Event()
        self._stop_reason: str | None = None
        self._planned_slot: ScenePlannerResult | None = None
        self._slot_lock = asyncio.Lock()
        self._plan_ready = asyncio.Event()
        self._slot_empty = asyncio.Event()
        self._slot_empty.set()  # planner starts immediately
        self._in_flight: dict[str, _PushedScene] = {}
        self._recently_visited: deque[str] = deque(maxlen=config.recently_visited_window)

    @property
    def state(self) -> AutonomousLoopState:
        return self._state

    async def run(self) -> AutonomousLoopReport:
        started_at = self._clock()
        ok = True

        logger.info(
            "autonomous_loop.start",
            extra={
                "max_scenes": self._config.max_scenes,
                "timeout_sec": self._config.timeout_sec,
                "vision_enabled": self._config.vision_enabled,
            },
        )
        planner_task = asyncio.create_task(self._planner_worker(), name="autonomous_planner")
        pusher_task = asyncio.create_task(self._pusher_worker(), name="autonomous_pusher")
        watcher_task = asyncio.create_task(self._watcher_worker(), name="autonomous_watcher")

        try:
            while not self._stop_event.is_set():
                budget = self._budget_check(started_at)
                if budget is not None:
                    self._raise_stop(budget)
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._config.main_tick_interval_sec)
                except asyncio.TimeoutError:
                    continue
        finally:
            self._stop_event.set()
            self._plan_ready.set()
            self._slot_empty.set()
            for task in (planner_task, pusher_task, watcher_task):
                task.cancel()
            await asyncio.gather(planner_task, pusher_task, watcher_task, return_exceptions=True)

        stop_reason = self._stop_reason or "completed"
        self._state.last_stop_reason = stop_reason
        if stop_reason in ("planner_failure_alarm", "browser_failure_alarm"):
            ok = False

        if self._latest_memory is None:
            self._latest_memory = compact_memory(
                self._event_log, current_state=f"Autonomous loop stopped: {stop_reason}."
            )

        return AutonomousLoopReport(
            ok=ok,
            stop_reason=stop_reason,
            state=self._state,
            runtime_status=self._latest_runtime_status,
            memory_recent=self._latest_memory.recent_summary,
            elapsed_sec=round(self._clock() - started_at, 2),
        )

    async def _planner_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._slot_empty.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            try:
                scene = await self._plan_one_scene()
            except asyncio.CancelledError:
                return
            except ScenePlannerError as e:
                self._record_planner_failure(None, e)
                if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
                    self._raise_stop("planner_failure_alarm")
                    return
                await asyncio.sleep(self._config.planner_retry_backoff_sec)
                continue
            except Exception as e:  # noqa: BLE001 - planner must not crash the loop
                self._record_planner_failure(None, e)
                if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
                    self._raise_stop("planner_failure_alarm")
                    return
                await asyncio.sleep(self._config.planner_retry_backoff_sec)
                continue
            self._state.consecutive_planner_failures = 0
            async with self._slot_lock:
                self._planned_slot = scene
                self._plan_ready.set()
                self._slot_empty.clear()
            logger.info(
                "autonomous_loop.scene_planned",
                extra={
                    "title": scene.plan.title,
                    "url": scene.request.url,
                    "cues": len(scene.plan.cues),
                    "used_fallback": scene.used_fallback,
                },
            )

    async def _pusher_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._plan_ready.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            if self._config.max_scenes is not None and self._state.scenes_pushed >= self._config.max_scenes:
                self._raise_stop("max_scenes_reached")
                return
            # Voice gate: don't push if HeyGen runway is still high (e.g.
            # an earlier push hasn't drained, or another producer is alive).
            # Browser action completion is tracked by watcher_worker and must
            # never block the voice runway.
            if not await self._wait_until_runway_low():
                return

            async with self._slot_lock:
                scene = self._planned_slot
                self._planned_slot = None
                self._plan_ready.clear()
                self._slot_empty.set()  # planner can start the next one immediately

            if scene is None:
                continue

            segment_id = self._next_segment_id()
            self._state.last_segment_id = segment_id
            commit = self._runtime.accept_plan(scene.plan, segment_id=segment_id)
            if not commit.accepted:
                self._record_planner_failure(segment_id, ScenePlannerError(commit.reason))
                continue
            push = await self._push_committed_segment(segment_id)
            if push is None:
                return
            if not push.pushed:
                continue

            self._state.scenes_pushed += 1
            self._in_flight[segment_id] = _PushedScene(
                segment_id=segment_id,
                target_actions=len(scene.plan.cues),
                pushed_at=self._clock(),
                title=scene.plan.title,
                used_fallback=scene.used_fallback,
            )
            self._resolve_in_flight_once(now=self._clock())
            logger.info(
                "autonomous_loop.scene_pushed",
                extra={
                    "segment_id": segment_id,
                    "title": scene.plan.title,
                    "estimated_speech_sec": scene.plan.estimated_speech_sec,
                    "scenes_pushed": self._state.scenes_pushed,
                },
            )
            scene_url = (scene.request.url or "").strip()
            if scene_url:
                self._recently_visited.append(scene_url)

    async def _push_committed_segment(self, segment_id: str) -> PushResult | None:
        """Push the committed segment, retrying benign runway races.

        `/producer/push_segment` has its own final runway gate. If runway
        rises between our status poll and the POST, the correct behavior is
        to wait and retry the same committed segment. Recording that as a
        failed browser scene leaves stale speech in the committed queue and
        can mismatch the next plan with the previous text.
        """
        while not self._stop_event.is_set():
            try:
                push = await self._runtime.push_next_if_needed()
            except Exception as e:  # noqa: BLE001 - push errors must not crash the loop
                self._record_browser_failure(segment_id, f"push raised {type(e).__name__}: {e}")
                if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
                    self._raise_stop("browser_failure_alarm")
                return None

            if push.pushed:
                return push

            logger.info(
                "autonomous_loop.push_rejected",
                extra={
                    "segment_id": segment_id,
                    "reason": push.reason,
                    "runway_sec": push.runway_sec,
                },
            )
            if _is_runway_deferral(push.reason):
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._config.push_poll_interval_sec)
                    return None
                except asyncio.TimeoutError:
                    continue

            self._record_browser_failure(segment_id, f"push not accepted: {push.reason}")
            if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
                self._raise_stop("browser_failure_alarm")
                return None
            return push
        return None

    async def _watcher_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(self._config.actions_poll_interval_sec)
            except asyncio.CancelledError:
                return
            self._resolve_in_flight_once(now=self._clock())
            if self._stop_event.is_set():
                return
            if (
                self._config.max_scenes is not None
                and self._state.scenes_pushed >= self._config.max_scenes
            ):
                self._raise_stop("max_scenes_reached")
                return

    def _resolve_in_flight_once(self, *, now: float) -> None:
        for seg_id, pushed in list(self._in_flight.items()):
            observed = _count_browser_actions(self._event_log, segment_id=seg_id)
            if pushed.target_actions == 0 or observed >= pushed.target_actions:
                self._mark_completed(pushed)
                self._in_flight.pop(seg_id, None)
            elif now - pushed.pushed_at > self._config.actions_wait_timeout_sec:
                self._record_browser_failure(
                    seg_id,
                    f"only {observed}/{pushed.target_actions} browser actions in "
                    f"{self._config.actions_wait_timeout_sec:.1f}s",
                )
                self._in_flight.pop(seg_id, None)
                if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
                    self._raise_stop("browser_failure_alarm")
                    return

    async def _plan_one_scene(self) -> ScenePlannerResult:
        page = await self._executor.snapshot()
        memory = self._latest_memory or _seed_prompt_memory(self._config)
        page_screenshot: bytes | None = None
        if self._config.vision_enabled:
            try:
                page_screenshot = await self._executor.screenshot_bytes(full_page=False, jpeg_quality=70)
            except Exception as e:  # noqa: BLE001 - vision is optional; text fallback is fine
                logger.warning("autonomous_loop.vision_screenshot_failed", extra={"error": str(e)})
        context = ScenePlannerContext(
            page=page,
            fallback_url=self._config.fallback_url,
            memory=memory,
            show_goal=self._config.show_goal,
            recently_visited_urls=tuple(self._recently_visited),
            page_screenshot=page_screenshot,
            screenshot_mime="image/jpeg",
        )
        return await self._planner.plan_next_scene(context)

    async def _wait_until_runway_low(self) -> bool:
        while not self._stop_event.is_set():
            try:
                status = await self._runtime.status()
            except Exception as e:  # noqa: BLE001 - producer hiccups must not crash the loop
                logger.warning("autonomous_loop.runtime_status_failed", extra={"error": str(e)})
                await asyncio.sleep(self._config.push_poll_interval_sec)
                continue
            self._latest_runtime_status = status
            if status.snapshot.heygen_runway_sec <= self._config.heygen_push_below_sec:
                return True
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                )
            except asyncio.TimeoutError:
                continue
        return False

    def _budget_check(self, started_at: float) -> str | None:
        if (
            self._config.max_scenes is not None
            and self._state.scenes_pushed >= self._config.max_scenes
        ):
            return "max_scenes_reached"
        if (
            self._config.timeout_sec is not None
            and (self._clock() - started_at) >= self._config.timeout_sec
        ):
            return "timeout_reached"
        return None

    def _next_segment_id(self) -> str:
        nonce = self._state.scenes_pushed + self._state.scenes_failed + 1
        return f"auto-{int(self._clock() * 1000):x}-{nonce:04d}"

    def _mark_completed(self, pushed: _PushedScene) -> None:
        self._state.scenes_completed += 1
        self._state.consecutive_browser_failures = 0
        self._event_log.append(
            StreamEvent(
                type=EventType.SEGMENT_COMPLETED,
                segment_id=pushed.segment_id,
                payload={
                    "title": pushed.title,
                    "actions_observed": pushed.target_actions,
                    "used_fallback": pushed.used_fallback,
                },
            )
        )
        logger.info(
            "autonomous_loop.scene_completed",
            extra={
                "segment_id": pushed.segment_id,
                "title": pushed.title,
                "scenes_completed": self._state.scenes_completed,
                "max_scenes": self._config.max_scenes,
            },
        )
        if self._state.scenes_completed % self._config.memory_compact_every_n_scenes == 0:
            self._latest_memory = compact_memory(
                self._event_log,
                current_state=(
                    f"Pipelined autonomous loop in flight. "
                    f"Scenes completed: {self._state.scenes_completed}. "
                    f"Last title: {pushed.title}."
                ),
            )

    def _record_planner_failure(self, segment_id: str | None, error: Exception) -> None:
        self._state.scenes_failed += 1
        self._state.consecutive_planner_failures += 1
        self._state.total_planner_failures += 1
        self._state.last_error = f"planner: {error}"
        self._event_log.append(
            StreamEvent(
                type=EventType.ERROR,
                segment_id=segment_id,
                payload={
                    "source": "autonomous_loop",
                    "kind": "planner_failure",
                    "consecutive": self._state.consecutive_planner_failures,
                    "error": str(error),
                },
            )
        )
        if self._state.consecutive_planner_failures >= self._config.max_consecutive_planner_failures:
            logger.error(
                "autonomous_loop.planner_failure_alarm",
                extra={
                    "consecutive": self._state.consecutive_planner_failures,
                    "total": self._state.total_planner_failures,
                    "last_error": str(error),
                },
            )

    def _record_browser_failure(self, segment_id: str, reason: str) -> None:
        self._state.scenes_failed += 1
        self._state.consecutive_browser_failures += 1
        self._state.total_browser_failures += 1
        self._state.last_error = f"browser: {reason}"
        self._event_log.append(
            StreamEvent(
                type=EventType.SEGMENT_ABANDONED,
                segment_id=segment_id,
                payload={
                    "source": "autonomous_loop",
                    "kind": "browser_failure",
                    "consecutive": self._state.consecutive_browser_failures,
                    "reason": reason,
                },
            )
        )
        if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
            logger.error(
                "autonomous_loop.browser_failure_alarm",
                extra={
                    "consecutive": self._state.consecutive_browser_failures,
                    "total": self._state.total_browser_failures,
                    "last_reason": reason,
                },
            )

    def _raise_stop(self, reason: str) -> None:
        if self._stop_reason is None:
            self._stop_reason = reason
        self._stop_event.set()


def _count_browser_actions(event_log: EventLog, *, segment_id: str) -> int:
    """Count CUE outcomes — successful executions AND failed/skipped attempts.

    Counts BOTH BROWSER_ACTION events (the success path) AND ERROR events
    that carry marker_type='CUE' (action_failed, skipped_blocked_segment).
    Each represents one CUE marker that has been resolved for this segment.

    Why count failures too: the pusher worker uses this count to decide
    when a segment's actions are 'done observing,' so it can push the next
    scene. If a CUE fails or skips (e.g. page got blocked after navigate
    and subsequent scroll/highlight CUEs are skipped), it's still RESOLVED
    — just with a non-success outcome. The previous behavior left those
    segments in_flight indefinitely, deadlocking the pusher and starving
    HeyGen's audio buffer until the server idle-timed-out the session.

    Excludes ERRORs with no marker_type (e.g. page_blocked_after_navigation,
    post_navigation_snapshot_failed) because those are side-channel
    warnings, not CUE-level outcomes.
    """
    count = 0
    for event in event_log.by_type(EventType.BROWSER_ACTION, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("marker_type") == "CUE":
            count += 1
    for event in event_log.by_type(EventType.ERROR, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("marker_type") == "CUE":
            count += 1
    return count


def _is_runway_deferral(reason: str | None) -> bool:
    if not reason:
        return False
    lowered = reason.lower()
    return "runway" in lowered and ("above" in lowered or "threshold" in lowered)


def _seed_prompt_memory(config: AutonomousLoopConfig) -> PromptMemory:
    return PromptMemory(
        current_state="Autonomous loop is starting its first scene.",
        recent_summary="No prior scenes yet.",
        long_summary="The single-scene autonomous loop has been verified end-to-end against real HeyGen canary.",
        durable_rules=config.durable_rules,
    )
