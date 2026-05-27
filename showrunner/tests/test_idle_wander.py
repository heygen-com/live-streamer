"""Unit tests for the IdleWander background gesture worker."""

from __future__ import annotations

import asyncio

import pytest

from showrunner.idle_wander import IdleWander, IdleWanderConfig


class _FakeMouse:
    def __init__(self) -> None:
        self.wheel_calls: list[tuple[int, int]] = []

    async def wheel(self, dx: int, dy: int) -> None:
        self.wheel_calls.append((dx, dy))


class _FakePage:
    def __init__(self) -> None:
        self.mouse = _FakeMouse()


class _FakeExecutor:
    """Minimal shape of BrowserExecutor that IdleWander cares about."""

    def __init__(self, *, viewport_w: int = 1280, viewport_h: int = 800) -> None:
        self.page = _FakePage()
        self.cursor_pos = (640.0, 400.0)
        self._size = {"width": viewport_w, "height": viewport_h}
        self.move_calls: list[tuple[float, float, str]] = []

    async def viewport_size(self) -> dict[str, int]:
        return self._size

    async def _move_cursor(self, x: float, y: float, cursor: str = "default") -> None:
        self.move_calls.append((x, y, cursor))
        self.cursor_pos = (x, y)


@pytest.mark.asyncio
async def test_idle_wander_fires_gestures_over_time() -> None:
    executor = _FakeExecutor()
    wander = IdleWander(
        executor=executor,
        config=IdleWanderConfig(
            min_interval_sec=0.005,
            max_interval_sec=0.010,
            scroll_weight=0.5,
            drift_weight=0.5,
        ),
    )
    wander.start()
    await asyncio.sleep(0.20)
    await wander.stop()
    total = len(executor.page.mouse.wheel_calls) + len(executor.move_calls)
    assert total >= 4, f"expected at least 4 gestures in 200ms, got {total}"


@pytest.mark.asyncio
async def test_idle_wander_stop_cancels_cleanly() -> None:
    executor = _FakeExecutor()
    wander = IdleWander(executor=executor)
    wander.start()
    await asyncio.sleep(0.02)
    await wander.stop()
    # start/stop should be idempotent
    await wander.stop()


@pytest.mark.asyncio
async def test_idle_wander_survives_gesture_exceptions() -> None:
    """A flaky executor must not crash the wander loop."""

    class _FlakyExecutor(_FakeExecutor):
        async def _move_cursor(self, x: float, y: float, cursor: str = "default") -> None:
            raise RuntimeError("flaky")

    executor = _FlakyExecutor()
    wander = IdleWander(
        executor=executor,
        config=IdleWanderConfig(
            min_interval_sec=0.005,
            max_interval_sec=0.010,
            scroll_weight=0.0,
            drift_weight=1.0,
        ),
    )
    wander.start()
    await asyncio.sleep(0.15)
    # Loop should still be alive after multiple exceptions.
    assert wander._task is not None  # noqa: SLF001 - inspecting state for the test
    assert not wander._task.done()  # noqa: SLF001
    await wander.stop()


@pytest.mark.asyncio
async def test_idle_wander_falls_through_to_scroll_when_mouse_lock_held() -> None:
    """When a real cue is holding the executor's mouse lock, the
    wander tick must not fire a drift (which would fight the real
    cursor). It must instead fall through to a scroll — a visible
    action that uses the wheel and doesn't compete for the cursor.

    This guards the spec rule "the screen must never sit still":
    even when drift is unavailable, SOMETHING visible must still
    fire, never silence.
    """
    executor = _FakeExecutor()
    # Simulate a real cue holding the cursor lock.
    executor._mouse_lock = asyncio.Lock()
    await executor._mouse_lock.acquire()
    wander = IdleWander(
        executor=executor,
        config=IdleWanderConfig(
            min_interval_sec=0.005,
            max_interval_sec=0.010,
            # Force drift on every random pick — without the lock
            # gate, every gesture would be a cursor move.
            scroll_weight=0.0,
            drift_weight=1.0,
        ),
    )
    wander.start()
    await asyncio.sleep(0.20)
    await wander.stop()
    executor._mouse_lock.release()

    # Drift must have been skipped (no cursor moves), and scroll must
    # have fired in its place (visible action, never silent).
    assert executor.move_calls == [], (
        "drift gesture must not fire while the mouse lock is held; "
        f"got moves: {executor.move_calls}"
    )
    assert len(executor.page.mouse.wheel_calls) >= 4, (
        "mouse-lock-held ticks must fall through to scroll (visible "
        f"action), not silence; got wheel calls: {executor.page.mouse.wheel_calls}"
    )


@pytest.mark.asyncio
async def test_idle_wander_drift_stays_within_viewport() -> None:
    executor = _FakeExecutor(viewport_w=800, viewport_h=600)
    wander = IdleWander(
        executor=executor,
        config=IdleWanderConfig(
            min_interval_sec=0.005,
            max_interval_sec=0.010,
            scroll_weight=0.0,
            drift_weight=1.0,
            drift_stddev_x=10000.0,  # absurdly large to force clamping
            drift_stddev_y=10000.0,
        ),
    )
    wander.start()
    await asyncio.sleep(0.20)
    await wander.stop()
    for x, y, _cursor in executor.move_calls:
        assert 40.0 <= x <= 760.0
        assert 40.0 <= y <= 560.0
