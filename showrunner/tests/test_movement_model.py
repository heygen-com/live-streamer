import random

import pytest

from showrunner.movement_model import cursor_path, wander_targets, wheel_deltas


def test_cursor_path_has_oxy_style_phases_and_lands_exactly() -> None:
    path = cursor_path(20, 40, 900, 500, rng=random.Random(3))

    assert path[-1].x == pytest.approx(900)
    assert path[-1].y == pytest.approx(500)
    assert {"accelerate", "cruise", "decelerate", "precision", "settle"} & {p.phase for p in path}
    assert any(p.phase == "correction" for p in path)


def test_cursor_path_speed_scale_changes_total_sleep() -> None:
    fast = cursor_path(0, 0, 800, 400, speed_scale=0.5, rng=random.Random(4))
    slow = cursor_path(0, 0, 800, 400, speed_scale=2.0, rng=random.Random(4))

    assert sum(p.sleep_sec for p in slow) > sum(p.sleep_sec for p in fast)


def test_wheel_deltas_sum_exactly_and_have_phases() -> None:
    deltas = wheel_deltas(1234, max_step=95, base_delay_ms=18, rng=random.Random(5))

    assert sum(item.delta for item in deltas) == 1234
    assert len(deltas) > 8
    assert {"accelerate", "cruise", "decelerate"} & {item.phase for item in deltas}


def test_wander_targets_stay_inside_viewport() -> None:
    points = wander_targets(600, 350, width=1280, height=720, duration_ms=1800, rng=random.Random(6))

    assert len(points) >= 2
    for x, y, delay_ms in points:
        assert 0 <= x <= 1280
        assert 0 <= y <= 720
        assert delay_ms >= 90
