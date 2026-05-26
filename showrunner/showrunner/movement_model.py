"""Humanized cursor and wheel movement primitives.

This module is intentionally small and dependency-free. It borrows the useful
ideas from OxyMouse-style generators (movement phases, acceleration,
correction, tremor) without vendoring the package into the live cue hot path.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass


@dataclass(frozen=True)
class MovementPoint:
    x: float
    y: float
    sleep_sec: float
    phase: str


@dataclass(frozen=True)
class WheelDelta:
    delta: int
    delay_ms: int
    phase: str


def cursor_path(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    min_steps: int = 14,
    max_steps: int = 36,
    speed_scale: float = 1.0,
    correction: bool = True,
    rng: random.Random | None = None,
) -> list[MovementPoint]:
    """Generate a visible cursor path with phases.

    Shape:
    - accelerate away from the start,
    - cruise across a curved path,
    - decelerate near the target,
    - optionally make one tiny corrective nudge near the target.

    Returns exact final target as the last point.
    """

    r = rng or random
    speed_scale = max(0.25, min(float(speed_scale), 4.0))
    dx = x1 - x0
    dy = y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 4.0:
        return [MovementPoint(float(x1), float(y1), 0.012 * speed_scale, "tiny")]

    steps = max(min_steps, min(max_steps, int(min_steps + dist / 46.0)))
    perp_x = -dy / dist
    perp_y = dx / dist
    side = r.choice((-1.0, 1.0))
    offset = max(18.0, min(150.0, dist * r.uniform(0.12, 0.24))) * side
    mx = (x0 + x1) / 2.0 + perp_x * offset
    my = (y0 + y1) / 2.0 + perp_y * offset

    points: list[MovementPoint] = []
    for i in range(steps):
        raw = i / (steps - 1) if steps > 1 else 1.0
        eased = _ease_in_out(raw)
        phase = _phase(raw)
        bx = (1 - eased) ** 2 * x0 + 2 * (1 - eased) * eased * mx + eased**2 * x1
        by = (1 - eased) ** 2 * y0 + 2 * (1 - eased) * eased * my + eased**2 * y1
        jitter = _phase_jitter(phase)
        bx += r.gauss(0.0, jitter)
        by += r.gauss(0.0, jitter)
        cruise = math.sin(math.pi * raw)
        sleep_sec = (0.005 + 0.019 * (1 - cruise) + r.uniform(0.0, 0.004)) * speed_scale
        points.append(MovementPoint(bx, by, sleep_sec, phase))

    if correction and dist > 60 and len(points) >= 4:
        near_x = x1 + r.uniform(-3.2, 3.2)
        near_y = y1 + r.uniform(-2.6, 2.6)
        points[-2] = MovementPoint(near_x, near_y, points[-2].sleep_sec, "correction")

    points[-1] = MovementPoint(float(x1), float(y1), 0.008 * speed_scale, "settle")
    return points


def wheel_deltas(amount: int, *, max_step: int, base_delay_ms: int, rng: random.Random | None = None) -> list[WheelDelta]:
    """Generate eased wheel deltas that sum exactly to amount."""

    if amount == 0:
        return []
    r = rng or random
    sign = 1 if amount > 0 else -1
    total = abs(int(amount))
    max_step = max(30, int(max_step))
    base_delay_ms = max(0, int(base_delay_ms))
    steps = max(7, min(30, math.ceil(total / max_step) + 5))
    points = [0.0]
    for i in range(1, steps + 1):
        points.append(_ease_in_out(i / steps))

    out: list[WheelDelta] = []
    consumed = 0
    for i in range(1, len(points)):
        raw_delta = total * (points[i] - points[i - 1])
        delta = int(round(raw_delta))
        if i == len(points) - 1:
            delta = total - consumed
        if delta == 0:
            continue
        consumed += delta
        phase = _phase((i - 1) / max(1, steps - 1))
        cruise = math.sin(math.pi * ((i - 1) / max(1, steps - 1)))
        delay = int(base_delay_ms * (0.45 + 0.75 * (1 - cruise)) + r.randint(0, 9))
        out.append(WheelDelta(sign * delta, max(0, delay), phase))
    return out


def wander_targets(
    x: float,
    y: float,
    *,
    width: int,
    height: int,
    duration_ms: int,
    rng: random.Random | None = None,
) -> list[tuple[float, float, int]]:
    """Generate target points for visible reading/browsing cursor drift."""

    r = rng or random
    duration_ms = max(250, min(int(duration_ms), 8_000))
    moves = max(2, min(9, duration_ms // 380))
    points: list[tuple[float, float, int]] = []
    cur_x, cur_y = float(x), float(y)
    for i in range(moves):
        radius_x = r.uniform(28, 110)
        radius_y = r.uniform(14, 70)
        if i % 3 == 2:
            radius_x *= 1.8
            radius_y *= 1.5
        next_x = min(max(12.0, cur_x + r.uniform(-radius_x, radius_x)), max(12.0, width - 12.0))
        next_y = min(max(12.0, cur_y + r.uniform(-radius_y, radius_y)), max(12.0, height - 12.0))
        delay_ms = r.randint(90, max(120, int(duration_ms / max(1, moves))))
        points.append((next_x, next_y, delay_ms))
        cur_x, cur_y = next_x, next_y
    return points


def _ease_in_out(t: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def _phase(t: float) -> str:
    if t < 0.18:
        return "accelerate"
    if t < 0.72:
        return "cruise"
    if t < 0.92:
        return "decelerate"
    return "precision"


def _phase_jitter(phase: str) -> float:
    if phase == "accelerate":
        return 0.75
    if phase == "cruise":
        return 0.95
    if phase == "decelerate":
        return 0.55
    return 0.28
