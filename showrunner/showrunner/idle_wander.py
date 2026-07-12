"""Background micro-gesture worker — the screen is NEVER allowed to sit still.

A live avatar reading a script must visibly be alive. If the cursor
stops moving and the page stops scrolling, the audience reads it as
either a pre-recorded video or a frozen stream. So between explicit
cues, IdleWander keeps firing low-amplitude visible gestures forever:
either a wheel scroll (doom-scrolling style) or a cursor drift.

Rules:
- Every tick produces a VISIBLE action. There is no silent-pause
  branch — silent ticks would defeat the whole purpose.
- When the executor's mouse lock is held (a real cue is moving the
  cursor), the drift branch yields so it doesn't fight the real cue;
  in that case we fall through to a scroll instead, which uses the
  wheel and doesn't compete for the cursor.
- Errors are swallowed and logged. The wander loop never dies.

This worker is started at process startup and runs until shutdown,
so it covers ALL gaps: between scenes, during planner stalls, during
runway waits, during HLS hiccups. Anything that would otherwise show
a still frame.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdleWanderConfig:
    # Cadence widened from 1.8-4.0s to 3.5-7.0s (operator feedback
    # 2026-05-28: "idle_wander timing is sometimes really bad and it
    # interrupts the bit"). Lower bound 3.5s keeps the screen alive but
    # less frantic; upper bound 7.0s gives breathing room between
    # gestures so they don't tread on the avatar's mid-sentence beats.
    # Idle wander is still SUPPRESSED entirely while a real cue holds
    # the mouse lock (see _mouse_lock_held / _fire_gesture below).
    min_interval_sec: float = 3.5
    max_interval_sec: float = 7.0
    # Drift slightly preferred over scroll: a quiet cursor wiggle reads
    # as "thinking" without changing the viewport position (which can
    # interrupt a cue queued against the current scroll position).
    scroll_weight: float = 0.40
    drift_weight: float = 0.60
    drift_stddev_x: float = 90.0
    drift_stddev_y: float = 60.0
    # Scroll amounts kept SMALL (2026-06-04: dropped 90/110/160) so an idle
    # scroll firing in the snapshot→fire window of a queued cue can't move the
    # page far enough to push its target off-screen. A 40-60px nudge reads as
    # "alive" without relocating content the next cue is anchored to.
    scroll_amounts: tuple[int, ...] = (-60, -40, -30, 40, 60)


class IdleWander:
    def __init__(self, executor, *, config: IdleWanderConfig = IdleWanderConfig()):
        self._executor = executor
        self._cfg = config
        self._task: asyncio.Task | None = None
        self._rng = random.Random()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="idle_wander")
            logger.info("idle_wander.started")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - idle worker must die quietly
            pass
        self._task = None
        logger.info("idle_wander.stopped")

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._rng.uniform(self._cfg.min_interval_sec, self._cfg.max_interval_sec))
                await self._fire_gesture()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - never crash the live show
                logger.warning("idle_wander.gesture_failed", exc_info=True)

    def _mouse_lock_held(self) -> bool:
        """True if a real cue is currently moving the cursor. Probed
        via the executor's asyncio.Lock without acquiring it. Tolerant
        of test fakes that don't expose the lock."""
        lock = getattr(self._executor, "_mouse_lock", None)
        try:
            return bool(lock and lock.locked())
        except Exception:  # noqa: BLE001 - never block the wander loop on a probe failure
            return False

    async def _fire_gesture(self) -> None:
        # If a real cue is holding the cursor lock, stay COMPLETELY out of the
        # way — do nothing this tick (2026-06-04). The old code scrolled here,
        # but a wander scroll moves the viewport via the wheel (it bypasses the
        # lock), shifting the page out from under the cue whose target box was
        # captured at snapshot time → stale/offscreen boxes, `no_box`, and
        # "scroll changed the viewport" planner rejections. Drift would fight the
        # cursor. Both are wrong while a real cue owns the page, so: skip.
        if self._mouse_lock_held():
            return
        choice = self._rng.choices(
            population=("scroll", "drift"),
            weights=(self._cfg.scroll_weight, self._cfg.drift_weight),
            k=1,
        )[0]
        if choice == "scroll":
            await self._fire_scroll()
        else:
            await self._fire_drift()

    async def _fire_scroll(self) -> None:
        amount = self._rng.choice(self._cfg.scroll_amounts)
        # Prefer the executor's _smooth_scroll (chunks the wheel into
        # ~95px steps with ~18ms delays so the scroll animates rather
        # than jumps). Real BrowserExecutor has it; test fakes may not,
        # so fall back to a single wheel event.
        smooth = getattr(self._executor, "_smooth_scroll", None)
        if callable(smooth):
            await smooth(amount)
        else:
            await self._executor.page.mouse.wheel(0, amount)

    async def _fire_drift(self) -> None:
        cur_x, cur_y = self._executor.cursor_pos
        size = await self._executor.viewport_size()
        target_x = _clamp(cur_x + self._rng.gauss(0.0, self._cfg.drift_stddev_x), 40.0, size["width"] - 40.0)
        target_y = _clamp(cur_y + self._rng.gauss(0.0, self._cfg.drift_stddev_y), 40.0, size["height"] - 40.0)
        await self._executor._move_cursor(target_x, target_y, "default")  # noqa: SLF001 - intentional


def _clamp(value: float, lo: float, hi: float) -> float:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value
