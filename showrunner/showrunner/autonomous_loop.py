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

from .browser_director import BrowserSceneRequest, PageSnapshot
from .browser_executor import BrowserExecutor
from .cues import BrowserCue
from .event_log import EventLog
from .events import EventType, StreamEvent
from .llm_scene_planner import ScenePlannerContext, ScenePlannerError, ScenePlannerResult
from .memory import PromptMemory, compact_memory
from .runtime import PushResult, RuntimeStatus, ShowrunnerRuntime
from .segment_plan import SegmentCue, SegmentPlan


logger = logging.getLogger(__name__)

_PAGE_CHANGING_OPS = frozenset({
    "navigate",
    "navigate_address_bar",
    "google_search",
    "back",
    "forward",
    "new_tab",
    "close_tab",
    "switch_tab",
    # Click can be local or navigational. If the director lets a click
    # through, treat it as a possible page handoff for preplanning safety.
    "click",
})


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

    `heygen_push_below_sec` is the voice runway gate the pusher worker
    watches. With the dedicated HeyGen queue, this is the only trigger for
    pushing the next prepared segment.

    Browser action completion does not gate voice pushes.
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
    heygen_push_below_sec: float = 45.0
    push_poll_interval_sec: float = 0.5
    actions_wait_timeout_sec: float = 120.0
    actions_poll_interval_sec: float = 0.5
    max_in_flight_scenes: int = 3
    main_tick_interval_sec: float = 0.25
    memory_compact_every_n_scenes: int = 3
    max_consecutive_planner_failures: int = 3
    max_consecutive_browser_failures: int = 3
    planner_retry_backoff_sec: float = 2.0
    recently_visited_window: int = 8
    vision_enabled: bool = True
    two_phase_planning: bool = True
    scout_navigation_mode: str = "shadow_preflight"  # shadow_preflight | timed_handoff | immediate_observe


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
    # Diff C observability: how long the most recent pusher cycle waited
    # at the runway gate before pushing. 0.0 = gate fired immediately
    # (runway was already low); >0 = we sat at the gate before the gate
    # condition (runway ≤ heygen_push_below_sec) was met.
    last_time_waiting_for_runway_sec: float = 0.0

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
            "last_time_waiting_for_runway_sec": self.last_time_waiting_for_runway_sec,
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
    fallback_reason: str | None = None
    blocks_preplanning: bool = False
    blocks_additional_push: bool = False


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
        preflight_executor: BrowserExecutor | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_debug_event: Callable[[str, dict[str, object]], None] | None = None,
    ):
        self._executor = executor
        self._preflight_executor = preflight_executor
        self._planner = planner
        self._runtime = runtime
        self._event_log = event_log
        self._config = config
        self._clock = clock
        # Optional bridge for Diff C observability — fires synchronously on
        # planner / pusher state transitions so external tooling (the run
        # script's debug sink → M1 /debug/showrunner_event → trace_live_e2e)
        # can see scene_attempt_count, repair_reasons, slot_ready_age,
        # time_waiting_for_runway, planning_blocked_reason, etc.
        # Returning None / raising in the callback is safe (we never let
        # observability affect the show).
        self._on_debug_event = on_debug_event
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
        self._skip_next_scout_once = False
        self._pending_preflight_page: PageSnapshot | None = None
        self._pending_preflight_screenshot: bytes | None = None
        self._pending_preflight_hint = ""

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
            slot_empty_ready_at = self._clock()
            try:
                await self._slot_empty.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            if self._max_scene_goal_reached():
                return
            if self._planning_budget_exhausted():
                # Diff C observability: emit ONCE per blocking window so
                # we can see in the trace WHY the planner isn't running.
                # In-flight cap or page-changing cue not-yet-completed are
                # the two normal-but-blocking cases.
                blocked_reason = self._planning_blocked_reason()
                logger.info(
                    "autonomous_loop.planning_blocked",
                    extra={
                        "planning_blocked_reason": blocked_reason,
                        "in_flight": len(self._in_flight),
                        "max_in_flight_scenes": self._config.max_in_flight_scenes,
                    },
                )
                self._emit_debug(
                    "planning_blocked",
                    {
                        "planning_blocked_reason": blocked_reason,
                        "in_flight": len(self._in_flight),
                        "max_in_flight_scenes": self._config.max_in_flight_scenes,
                    },
                )
                await asyncio.sleep(self._config.actions_poll_interval_sec)
                continue
            planning_started = self._clock()
            # `slot_ready_age` = how long the slot has been empty (i.e.
            # how long the planner has been free to start this scene). If
            # this is consistently > 0.5s, that's a signal that an outer
            # gate is keeping the planner idle when it could be planning.
            slot_ready_age = max(0.0, planning_started - slot_empty_ready_at)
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
            planning_sec = self._clock() - planning_started
            self._state.consecutive_planner_failures = 0
            if scene.used_fallback:
                logger.warning("autonomous_loop.planner_used_fallback reason=%s", scene.fallback_reason)
            async with self._slot_lock:
                self._planned_slot = scene
                self._plan_ready.set()
                self._slot_empty.clear()
            scene_planned_payload = {
                "title": scene.plan.title,
                "url": scene.request.url,
                "cues": len(scene.plan.cues),
                "used_fallback": scene.used_fallback,
                "fallback_reason": scene.fallback_reason,
                "planning_sec": round(planning_sec, 2),
                # Diff C observability: how many LLM attempts this scene
                # required, and what the validator rejected on each
                # failed attempt. With repair-attempts capped at 1, a
                # value > 2 should be impossible; repair_reasons lets us
                # see the actual rejection pattern over time.
                "scene_attempt_count": getattr(scene, "scene_attempt_count", 1),
                "repair_reasons": list(getattr(scene, "repair_reasons", ())),
                "slot_ready_age_sec": round(slot_ready_age, 2),
            }
            logger.info("autonomous_loop.scene_planned", extra=scene_planned_payload)
            self._emit_debug("scene_planned", scene_planned_payload)

    async def _pusher_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._plan_ready.wait()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set():
                return
            if self._max_scene_goal_reached():
                return
            if self._scene_push_budget_exhausted():
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.actions_poll_interval_sec
                    )
                except asyncio.TimeoutError:
                    continue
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

            if scene is None:
                self._slot_empty.set()
                continue

            segment_id = self._next_segment_id()
            self._state.last_segment_id = segment_id
            commit = self._runtime.accept_plan(scene.plan, segment_id=segment_id)
            if not commit.accepted:
                self._record_planner_failure(segment_id, ScenePlannerError(commit.reason))
                self._slot_empty.set()
                continue
            push = await self._push_committed_segment(segment_id)
            if push is None:
                return
            if not push.pushed:
                self._slot_empty.set()
                continue

            self._state.scenes_pushed += 1
            self._in_flight[segment_id] = _PushedScene(
                segment_id=segment_id,
                target_actions=len(scene.plan.cues),
                pushed_at=self._clock(),
                title=scene.plan.title,
                used_fallback=scene.used_fallback,
                fallback_reason=scene.fallback_reason,
                blocks_preplanning=_scene_blocks_preplanning(scene.plan),
                blocks_additional_push=_scene_blocks_additional_push(scene.plan),
            )
            self._resolve_in_flight_once(now=self._clock())
            self._slot_empty.set()  # planner can start the next one if the completion budget allows it
            scene_pushed_payload = {
                "segment_id": segment_id,
                "title": scene.plan.title,
                "estimated_speech_sec": scene.plan.estimated_speech_sec,
                "scenes_pushed": self._state.scenes_pushed,
                # Diff C observability: how long the pusher sat at the
                # runway gate before being allowed to push. >0 means
                # the planner was producing scenes faster than they
                # drain (over-committing); 0 means the gate is firing
                # at the edge of healthy runway (the target state).
                "time_waiting_for_runway_sec": self._state.last_time_waiting_for_runway_sec,
            }
            logger.info("autonomous_loop.scene_pushed", extra=scene_pushed_payload)
            self._emit_debug("scene_pushed", scene_pushed_payload)
            scene_url = (scene.request.url or "").strip()
            if scene_url:
                self._recently_visited.append(scene_url)
            if scene.plan.source == "scout_handoff":
                self._skip_next_scout_once = True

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
                and self._max_scene_goal_reached()
            ):
                self._raise_stop("max_scenes_reached")
                return

    def _resolve_in_flight_once(self, *, now: float) -> None:
        for seg_id, pushed in list(self._in_flight.items()):
            speech_abandonment = _speech_tracking_abandonment(self._event_log, segment_id=seg_id)
            if speech_abandonment is not None:
                reason = str(speech_abandonment.get("reason") or "unknown")
                swap_reason = str(speech_abandonment.get("swap_reason") or reason)
                self._record_browser_failure(
                    seg_id,
                    f"speech tracking abandoned after {swap_reason}",
                )
                self._in_flight.pop(seg_id, None)
                if self._state.consecutive_browser_failures >= self._config.max_consecutive_browser_failures:
                    self._raise_stop("browser_failure_alarm")
                    return
                continue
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
        used_pending_preflight = False
        page_screenshot: bytes | None = None
        if self._pending_preflight_page is not None:
            page = self._pending_preflight_page
            page_screenshot = self._pending_preflight_screenshot
            scout_hint = self._pending_preflight_hint
            used_pending_preflight = True
        else:
            page = await self._executor.snapshot()
            scout_hint = ""
        memory = self._latest_memory or _seed_prompt_memory(self._config)
        if used_pending_preflight:
            pass
        elif self._skip_next_scout_once:
            self._skip_next_scout_once = False
            scout_hint = _scout_hint(page.url, topic=page.title or page.url)
        elif self._config.two_phase_planning:
            scout_scene, page, scout_hint = await self._maybe_scout_page(page=page, memory=memory)
            if scout_scene is not None:
                return scout_scene

        if self._config.vision_enabled and page_screenshot is None and not used_pending_preflight:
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
            chat_summary=scout_hint or None,
            page_screenshot=page_screenshot,
            screenshot_mime="image/jpeg",
        )
        result = await self._planner.plan_next_scene(context)
        if used_pending_preflight:
            self._pending_preflight_page = None
            self._pending_preflight_screenshot = None
            self._pending_preflight_hint = ""
        return result

    async def _maybe_scout_page(
        self,
        *,
        page: PageSnapshot,
        memory: PromptMemory,
    ) -> tuple[ScenePlannerResult | None, PageSnapshot, str]:
        scout_fn = getattr(self._planner, "scout_next_page", None)
        if scout_fn is None:
            return None, page, ""
        context = ScenePlannerContext(
            page=page,
            fallback_url=self._config.fallback_url,
            memory=memory,
            show_goal=self._config.show_goal,
            recently_visited_urls=tuple(self._recently_visited),
        )
        try:
            scout = await scout_fn(context)
        except Exception as e:  # noqa: BLE001 - scouting is advisory
            logger.warning("autonomous_loop.scout_failed", extra={"error": str(e)})
            return None, page, ""
        target_url = str(getattr(scout, "url", "") or "").strip()
        if not target_url or target_url.rstrip("/") == page.url.rstrip("/"):
            topic = str(getattr(scout, "topic", "") or page.title or page.url).strip()
            return None, page, _scout_hint(page.url, topic=topic)

        if self._config.scout_navigation_mode == "shadow_preflight":
            topic = str(getattr(scout, "topic", "") or target_url).strip()
            if await self._preflight_target(target_url=target_url, topic=topic):
                logger.info(
                    "autonomous_loop.scout_preflight_observed",
                    extra={"url": target_url, "topic": topic},
                )
                return _build_scout_handoff_scene(
                    current_page=page,
                    target_url=target_url,
                    topic=topic,
                    fallback_url=self._config.fallback_url,
                    source_label=str(getattr(scout, "source_label", "") or "scout"),
                    raw_response=str(getattr(scout, "raw_response", "") or "scout_handoff"),
                ), page, _scout_hint(target_url, topic=topic)

        if self._config.scout_navigation_mode != "immediate_observe":
            topic = str(getattr(scout, "topic", "") or target_url).strip()
            logger.info(
                "autonomous_loop.scout_handoff_planned",
                extra={"url": target_url, "topic": topic},
            )
            return _build_scout_handoff_scene(
                current_page=page,
                target_url=target_url,
                topic=topic,
                fallback_url=self._config.fallback_url,
                source_label=str(getattr(scout, "source_label", "") or "scout"),
                raw_response=str(getattr(scout, "raw_response", "") or "scout_handoff"),
            ), page, _scout_hint(target_url, topic=topic)

        try:
            await self._executor.execute(BrowserCue(op="navigate", target=target_url))
            observed = await self._executor.snapshot()
        except Exception as e:  # noqa: BLE001 - failed scout should not kill planning
            logger.warning(
                "autonomous_loop.scout_navigation_failed",
                extra={"url": target_url, "error": str(e)},
            )
            return None, page, ""
        topic = str(getattr(scout, "topic", "") or observed.title or observed.url).strip()
        logger.info(
            "autonomous_loop.scout_observed",
            extra={"url": observed.url, "topic": topic},
        )
        return None, observed, _scout_hint(observed.url, topic=topic)

    async def _preflight_target(self, *, target_url: str, topic: str) -> bool:
        if self._preflight_executor is None:
            return False
        try:
            await self._preflight_executor.execute(BrowserCue(op="navigate", target=target_url))
            observed = await self._preflight_executor.snapshot()
            screenshot = None
            if self._config.vision_enabled:
                screenshot = await self._preflight_executor.screenshot_bytes(full_page=False, jpeg_quality=70)
        except Exception as e:  # noqa: BLE001 - preflight is an optimization; timed handoff is the fallback
            logger.warning(
                "autonomous_loop.scout_preflight_failed",
                extra={"url": target_url, "error": str(e)},
            )
            return False
        self._pending_preflight_page = observed
        self._pending_preflight_screenshot = screenshot
        self._pending_preflight_hint = _preflight_hint(observed.url, topic=topic)
        return True

    async def _wait_until_runway_low(self) -> bool:
        wait_started_at = self._clock()
        while not self._stop_event.is_set():
            try:
                status = await self._runtime.status()
            except Exception as e:  # noqa: BLE001 - producer hiccups must not crash the loop
                logger.warning("autonomous_loop.runtime_status_failed", extra={"error": str(e)})
                await asyncio.sleep(self._config.push_poll_interval_sec)
                continue
            self._latest_runtime_status = status
            session_id = status.producer_payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                logger.info("autonomous_loop.waiting_for_streaming_session")
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._config.push_poll_interval_sec
                    )
                except asyncio.TimeoutError:
                    continue
                return False
            if status.snapshot.heygen_runway_sec <= self._config.heygen_push_below_sec:
                # Diff C observability: how long the pusher waited at the
                # runway gate before being allowed to push. If consistently
                # 0s, the gate is never the bottleneck. If consistently
                # high, the planner is producing scenes faster than they
                # drain — runway is filling, we're over-committing.
                time_waiting_for_runway = max(0.0, self._clock() - wait_started_at)
                self._state.last_time_waiting_for_runway_sec = round(time_waiting_for_runway, 2)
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
            and self._max_scene_goal_reached()
        ):
            return "max_scenes_reached"
        if (
            self._config.timeout_sec is not None
            and (self._clock() - started_at) >= self._config.timeout_sec
        ):
            return "timeout_reached"
        return None

    def _scene_push_budget_exhausted(self) -> bool:
        if any(scene.blocks_additional_push for scene in self._in_flight.values()):
            return True
        if len(self._in_flight) >= max(1, self._config.max_in_flight_scenes):
            return True
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        )

    def _planning_budget_exhausted(self) -> bool:
        """Planning may run while a scene is in-flight; pushing may not.

        Keeping one prepared scene ready is what prevents silence between
        avatar chunks. `max_in_flight_scenes` still caps text that has already
        been sent to HeyGen; it should not stop Claude from drafting the next
        near-term scene.
        """

        if any(scene.blocks_preplanning for scene in self._in_flight.values()):
            return True
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        )

    def _emit_debug(self, kind: str, payload: dict[str, object]) -> None:
        """Best-effort observability bridge — never let it break the loop."""
        if self._on_debug_event is None:
            return
        try:
            self._on_debug_event(kind, payload)
        except Exception:  # noqa: BLE001 — observability must not affect the show
            pass

    def _planning_blocked_reason(self) -> str:
        """Diff C observability: a short string describing WHY the planner
        is currently blocked, for use in `autonomous_loop.planning_blocked`
        log entries. Snapshot — not stable history.
        """
        blocking = [s for s in self._in_flight.values() if s.blocks_preplanning]
        if blocking:
            ids = ",".join(sorted(s.segment_id for s in blocking))
            return f"in_flight_blocks_preplanning:{ids}"
        if (
            self._config.max_scenes is not None
            and self._state.scenes_completed + len(self._in_flight) >= self._config.max_scenes
        ):
            return "max_scenes_reached"
        return "unknown"

    def _max_scene_goal_reached(self) -> bool:
        return (
            self._config.max_scenes is not None
            and self._state.scenes_completed >= self._config.max_scenes
        )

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
                    "fallback_reason": pushed.fallback_reason,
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


def _speech_tracking_abandonment(event_log: EventLog, *, segment_id: str) -> dict | None:
    """Return the word_tracker abandonment payload for a pushed segment.

    If HeyGen rotates the session before /words reaches a pushed segment,
    the browser cues can never fire. The live loop should mark that scene
    failed immediately instead of burning the full browser-action timeout.
    """
    for event in event_log.by_type(EventType.ERROR, limit=500):
        if event.get("segment_id") != segment_id:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("source") == "word_tracker"
            and payload.get("kind") == "speech_tracking_abandoned"
        ):
            return payload
    return None


def _is_runway_deferral(reason: str | None) -> bool:
    if not reason:
        return False
    lowered = reason.lower()
    return "runway" in lowered and ("above" in lowered or "threshold" in lowered)


def _scene_blocks_preplanning(plan: SegmentPlan) -> bool:
    if plan.source == "scout_handoff":
        return False
    return any(cue.cue.op in _PAGE_CHANGING_OPS for cue in plan.cues)


def _scene_blocks_additional_push(plan: SegmentPlan) -> bool:
    return any(cue.cue.op in _PAGE_CHANGING_OPS for cue in plan.cues)


def _build_scout_handoff_scene(
    *,
    current_page: PageSnapshot,
    target_url: str,
    topic: str,
    fallback_url: str,
    source_label: str,
    raw_response: str,
) -> ScenePlannerResult:
    narration = (
        f"Alright, I found the next exhibit. I am opening the next exhibit now: {topic}. "
        "No verdict yet, no fake confidence. We are just moving the camera to the evidence. "
        "Once it loads, I will read the receipts properly before I roast the wallpaper."
    )
    plan = SegmentPlan(
        title=f"Open {topic}",
        narration=narration,
        cues=(
            SegmentCue(
                anchor="opening the next exhibit",
                cue=BrowserCue(op="navigate", target=target_url),
            ),
        ),
        source="scout_handoff",
    )
    request = BrowserSceneRequest(
        url=target_url,
        topic=topic,
        fallback_url=fallback_url,
        source_label=source_label or "scout",
        snapshot=current_page,
    )
    return ScenePlannerResult(
        request=request,
        plan=plan,
        raw_response=raw_response,
    )


def _scout_hint(url: str, *, topic: str) -> str:
    return (
        f"Scout phase already opened {url} for topic {topic}. "
        "Author the spoken scene from the current observed page and viewport. "
        "Keep url as the current page unless the page is blocked."
    )


def _preflight_hint(url: str, *, topic: str) -> str:
    return (
        f"Shadow preflight loaded {url} for topic {topic}. "
        "Author the next scene from this hidden preflight snapshot. "
        "The visible browser is expected to navigate there via the prior timed handoff cue; "
        "do not add another opening navigate cue unless the page appears mismatched."
    )


def _seed_prompt_memory(config: AutonomousLoopConfig) -> PromptMemory:
    return PromptMemory(
        current_state="Autonomous loop is starting its first scene.",
        recent_summary="No prior scenes yet.",
        long_summary="The single-scene autonomous loop has been verified end-to-end against real HeyGen canary.",
        durable_rules=config.durable_rules,
    )
