"""Unit tests for the humanized Bezier cursor-path generator."""

from __future__ import annotations

import math
import random

import pytest

from showrunner.browser_executor import _bezier_path


def test_bezier_path_short_move_returns_single_jump() -> None:
    path = _bezier_path(100.0, 100.0, 101.5, 101.5)
    assert len(path) == 1
    final_x, final_y, sleep_sec = path[-1]
    assert final_x == pytest.approx(101.5)
    assert final_y == pytest.approx(101.5)
    assert sleep_sec >= 0


def test_bezier_path_lands_on_target_exactly() -> None:
    path = _bezier_path(50.0, 50.0, 900.0, 700.0)
    final_x, final_y, _ = path[-1]
    assert final_x == pytest.approx(900.0)
    assert final_y == pytest.approx(700.0)


def test_bezier_path_step_count_scales_with_distance() -> None:
    rng = random.Random(0)
    short = _bezier_path(100.0, 100.0, 200.0, 200.0, rng=rng)
    rng = random.Random(0)
    long = _bezier_path(100.0, 100.0, 1500.0, 1500.0, rng=rng)
    assert len(long) > len(short)
    assert len(short) >= 14
    assert len(long) <= 32


def test_bezier_path_sleep_secs_are_non_negative() -> None:
    path = _bezier_path(0.0, 0.0, 800.0, 800.0)
    assert all(sleep >= 0 for _x, _y, sleep in path)


def test_bezier_path_bows_off_the_straight_line() -> None:
    """The Bezier path should NOT be the straight line from start to end.

    Verify by checking at least one intermediate point is meaningfully
    off the straight line between (0,0) and (1000, 0).
    """
    path = _bezier_path(0.0, 0.0, 1000.0, 0.0, rng=random.Random(42))
    # Straight-line y would be 0 for every step. Real Bezier with off-axis
    # control should produce a noticeable max |y| > 5px.
    max_abs_y = max(abs(y) for _x, y, _ in path)
    assert max_abs_y > 5.0, f"path looks linear, max |y|={max_abs_y}"


def test_bezier_path_cruise_is_faster_than_endpoints() -> None:
    """Cosine ease-in-out: sleeps near the endpoints should average longer
    than sleeps near the middle of the path.
    """
    path = _bezier_path(0.0, 0.0, 1000.0, 0.0, rng=random.Random(7))
    n = len(path)
    midpoint = n // 2
    end_sleeps = [s for _x, _y, s in path[:3] + path[-3:]]
    mid_sleeps = [s for _x, _y, s in path[max(0, midpoint - 2): midpoint + 2]]
    assert sum(end_sleeps) / len(end_sleeps) > sum(mid_sleeps) / len(mid_sleeps)


def test_cue_cursor_bounds_are_faster_than_default_path() -> None:
    """#2 primary (2026-05-31): cue cursor moves use tighter step bounds + a
    lower speed scale so a point cue executes in ~0.1-0.2s instead of ~0.4s —
    shrinking the serial backlog at the source while keeping every point cue."""
    from showrunner.browser_executor import _CUE_CURSOR_MIN_STEPS, _CUE_CURSOR_MAX_STEPS
    default = _bezier_path(120.0, 120.0, 900.0, 600.0, rng=random.Random(0))
    cue = _bezier_path(
        120.0, 120.0, 900.0, 600.0,
        min_steps=_CUE_CURSOR_MIN_STEPS, max_steps=_CUE_CURSOR_MAX_STEPS,
        speed_scale=0.7, rng=random.Random(0),
    )
    default_ms = sum(s for _x, _y, s in default) * 1000.0
    cue_ms = sum(s for _x, _y, s in cue) * 1000.0
    assert cue_ms < default_ms
    assert cue_ms < 250.0          # ~0.1-0.2s region, well under the 2500ms cap
    assert len(cue) < len(default)


def test_bezier_path_speed_scale_changes_sleep_duration() -> None:
    fast = _bezier_path(0.0, 0.0, 900.0, 300.0, rng=random.Random(11), speed_scale=0.5)
    slow = _bezier_path(0.0, 0.0, 900.0, 300.0, rng=random.Random(11), speed_scale=2.0)

    assert sum(s for _x, _y, s in slow) > sum(s for _x, _y, s in fast)
