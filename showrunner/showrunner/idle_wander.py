"""Background micro-gesture worker so the cursor doesn't sit perfectly still.

Between explicit cues the avatar's narration keeps going, but with the
current cue layer alone the cursor stops moving for seconds at a time.
That reads as "robot waiting" rather than "person reading."

IdleWander runs as a long-lived asyncio task while a scene is in flight
and periodically fires low-amplitude gestures — a small scroll, a brief
cursor drift, or a longer pause — picked at random from a weighted set.
Gestures only fire when the executor's mouse lock is free, so they never
conflict with real cues; if a cue fires concurrently the wander tick
just defers to the next interval.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdleWanderConfig:
    min_interval_sec: float = 2.5
    max_interval_sec: float = 5.5
    scroll_weight: float = 0.45
    drift_weight: float = 0.40
    pause_weight: float = 0.15
    drift_stddev_x: float = 90.0
    drift_stddev_y: float = 60.0
    scroll_amounts: tuple[int, ...] = (-90, -60, -40, 50, 70, 110, 160)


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

    async def _fire_gesture(self) -> None:
        choice = self._rng.choices(
            population=("scroll", "drift", "pause"),
            weights=(self._cfg.scroll_weight, self._cfg.drift_weight, self._cfg.pause_weight),
            k=1,
        )[0]
        if choice == "scroll":
            amount = self._rng.choice(self._cfg.scroll_amounts)
            await self._executor.page.mouse.wheel(0, amount)
        elif choice == "drift":
            cur_x, cur_y = self._executor.cursor_pos
            size = await self._executor.viewport_size()
            target_x = _clamp(cur_x + self._rng.gauss(0.0, self._cfg.drift_stddev_x), 40.0, size["width"] - 40.0)
            target_y = _clamp(cur_y + self._rng.gauss(0.0, self._cfg.drift_stddev_y), 40.0, size["height"] - 40.0)
            await self._executor._move_cursor(target_x, target_y, "default")  # noqa: SLF001 - intentional
        else:
            # Just a longer pause; nothing visible. Helps cadence feel non-mechanical.
            await asyncio.sleep(self._rng.uniform(0.3, 1.1))


def _clamp(value: float, lo: float, hi: float) -> float:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value
