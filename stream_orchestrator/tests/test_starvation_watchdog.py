"""Tests for the starvation watchdog.

Covers the pure decision core (`evaluate`) across the freeze lifecycle and the
recovery side effect (`_tick` finalizes the session via append_text("", final=True),
the same hook /debug/rotate_session uses).
"""

import asyncio

import pytest

from stream_orchestrator.session_clock import ClockAnchor, SessionClock
from stream_orchestrator.starvation_watchdog import StarvationWatchdog


def _anchor(session_id, current_time_sec, *, buffer_ahead_sec, sampled_at_wall_ms):
    return ClockAnchor(
        session_id=session_id,
        wall_time_at_session_t0_ms=sampled_at_wall_ms - int(current_time_sec * 1000),
        sampled_at_wall_ms=sampled_at_wall_ms,
        sample_video_current_time_sec=current_time_sec,
        buffer_ahead_sec=buffer_ahead_sec,
    )


def _watchdog(**kwargs):
    return StarvationWatchdog(
        supervisor=object(),
        session_clock=SessionClock(),
        stop_event=asyncio.Event(),
        buffer_floor_sec=0.75,
        freeze_grace_sec=12.0,
        **kwargs,
    )


def test_evaluate_advancing_current_time_never_recovers():
    wd = _watchdog()
    wall = 1_000_000
    # baseline
    wd.evaluate(_anchor("s1", 10.0, buffer_ahead_sec=0.0, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    # currentTime advances even with an empty buffer (live edge) → not a stall.
    d = wd.evaluate(_anchor("s1", 11.0, buffer_ahead_sec=0.0, sampled_at_wall_ms=wall + 1000),
                    "s1", now_monotonic=1.0, now_wall_ms=wall + 1000)
    assert d.recover is False
    assert d.reason == "currentTime advancing"


def test_evaluate_new_session_baseline_does_not_recover():
    wd = _watchdog()
    wall = 1_000_000
    d = wd.evaluate(_anchor("s1", 0.0, buffer_ahead_sec=0.0, sampled_at_wall_ms=wall),
                    "s1", now_monotonic=0.0, now_wall_ms=wall)
    assert d.recover is False
    assert d.reason == "new session baseline"


def test_evaluate_frozen_with_buffer_present_does_not_recover():
    wd = _watchdog()
    wall = 1_000_000
    wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=8.0, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    # currentTime frozen but the decoded buffer is healthy → paused/seeking, not
    # TTS starvation. Rotating wouldn't help.
    d = wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=8.0, sampled_at_wall_ms=wall + 20_000),
                    "s1", now_monotonic=20.0, now_wall_ms=wall + 20_000)
    assert d.recover is False
    assert d.reason == "currentTime frozen but buffer present"


def test_evaluate_freeze_under_grace_does_not_recover():
    wd = _watchdog()
    wall = 1_000_000
    # baseline
    wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    # first frozen+empty sample → grace timer STARTS here (frozen_for == 0)
    d0 = wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall + 1000),
                     "s1", now_monotonic=1.0, now_wall_ms=wall + 1000)
    assert d0.recover is False
    assert d0.frozen_for_sec == pytest.approx(0.0)
    # 5s into the freeze (< 12s grace) → still no recover
    d = wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall + 6000),
                    "s1", now_monotonic=6.0, now_wall_ms=wall + 6000)
    assert d.recover is False
    assert d.frozen_for_sec == pytest.approx(5.0)


def test_evaluate_starvation_past_grace_recovers():
    # The 2026-06-01 freeze: decoded buffer ~0 and currentTime frozen for >grace.
    wd = _watchdog()
    wall = 1_000_000
    # baseline
    wd.evaluate(_anchor("s1", 271.96, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    # freeze starts being tracked
    wd.evaluate(_anchor("s1", 271.96, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall + 1000),
                "s1", now_monotonic=1.0, now_wall_ms=wall + 1000)
    # 13s of frozen, empty buffer → recover
    d = wd.evaluate(_anchor("s1", 271.96, buffer_ahead_sec=0.04, sampled_at_wall_ms=wall + 14_000),
                    "s1", now_monotonic=14.0, now_wall_ms=wall + 14_000)
    assert d.recover is True
    assert d.frozen_for_sec is not None and d.frozen_for_sec >= 12.0


def test_evaluate_stale_anchor_does_not_recover():
    wd = _watchdog(anchor_max_age_ms=4000)
    wall = 1_000_000
    wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=0.0, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    # anchor is 10s old → wrapper stopped POSTing; not our failure mode.
    d = wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=0.0, sampled_at_wall_ms=wall),
                    "s1", now_monotonic=10.0, now_wall_ms=wall + 10_000)
    assert d.recover is False
    assert d.reason == "anchor stale"


def test_evaluate_no_streaming_session_resets():
    wd = _watchdog()
    wall = 1_000_000
    d = wd.evaluate(None, None, now_monotonic=0.0, now_wall_ms=wall)
    assert d.recover is False
    assert d.reason == "no streaming anchor"


def test_evaluate_buffer_unknown_does_not_recover():
    # Older wrapper omits buffer_ahead_sec → None. A frozen clock with unknown
    # buffer must not trigger recovery (we can't confirm starvation).
    wd = _watchdog()
    wall = 1_000_000
    wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=None, sampled_at_wall_ms=wall),
                "s1", now_monotonic=0.0, now_wall_ms=wall)
    d = wd.evaluate(_anchor("s1", 30.0, buffer_ahead_sec=None, sampled_at_wall_ms=wall + 20_000),
                    "s1", now_monotonic=20.0, now_wall_ms=wall + 20_000)
    assert d.recover is False
    assert d.reason == "currentTime frozen but buffer present"


class _FakeSession:
    def __init__(self, stream_id="s1", last_status="streaming"):
        self.stream_id = stream_id
        self.last_status = last_status
        self.finalized = False
        self.append_calls = []

    async def append_text(self, delta, final=False):
        self.append_calls.append((delta, final))
        self.finalized = final
        return 0


class _FakeSupervisor:
    def __init__(self, session):
        self._session = session

    @property
    def current_session(self):
        return self._session


@pytest.mark.asyncio
async def test_tick_finalizes_session_on_starvation():
    session = _FakeSession()
    clock = SessionClock()
    recovered = []
    wd = StarvationWatchdog(
        supervisor=_FakeSupervisor(session),
        session_clock=clock,
        stop_event=asyncio.Event(),
        buffer_floor_sec=0.75,
        freeze_grace_sec=12.0,
        on_recover=lambda d: recovered.append(d),
    )
    wall = 1_000_000
    mono = {"t": 0.0}
    wd._monotonic = lambda: mono["t"]
    wd._wall_ms = lambda: wall + int(mono["t"] * 1000)

    def set_anchor(ct, buf):
        clock.record(_anchor("s1", ct, buffer_ahead_sec=buf,
                             sampled_at_wall_ms=wall + int(mono["t"] * 1000)))

    # baseline
    set_anchor(271.96, 0.04)
    await wd._tick()
    assert session.finalized is False

    # freeze tracked
    mono["t"] = 1.0
    set_anchor(271.96, 0.04)
    await wd._tick()
    assert session.finalized is False

    # past grace → finalize to force rotation
    mono["t"] = 14.0
    set_anchor(271.96, 0.04)
    await wd._tick()
    assert session.finalized is True
    assert session.append_calls[-1] == ("", True)
    assert len(recovered) == 1


@pytest.mark.asyncio
async def test_tick_does_not_finalize_when_healthy():
    session = _FakeSession()
    clock = SessionClock()
    wd = StarvationWatchdog(
        supervisor=_FakeSupervisor(session),
        session_clock=clock,
        stop_event=asyncio.Event(),
        buffer_floor_sec=0.75,
        freeze_grace_sec=12.0,
    )
    wall = 1_000_000
    mono = {"t": 0.0}
    wd._monotonic = lambda: mono["t"]
    wd._wall_ms = lambda: wall + int(mono["t"] * 1000)

    clock.record(_anchor("s1", 10.0, buffer_ahead_sec=2.0, sampled_at_wall_ms=wall))
    await wd._tick()
    mono["t"] = 1.0
    clock.record(_anchor("s1", 11.0, buffer_ahead_sec=2.0, sampled_at_wall_ms=wall + 1000))
    await wd._tick()
    assert session.finalized is False
    assert session.append_calls == []
