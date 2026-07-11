"""SessionClock + /producer/session_clock SSE tests.

The audio-anchor channel is the contract that lets Module 2's word_tracker
schedule marker fires to align with the avatar's mouth instead of HeyGen's
SSE-emission moment. If anchors don't propagate correctly, every
SEG_START swap on the activity screen happens 5-10s before the avatar
speaks — exactly the bug this whole subsystem fixes.

Tests pin:
- ClockAnchor payload shape (consumed by browser-side word_tracker)
- record() bumps version monotonically
- SSE emits initial anchor on connect when one exists
- SSE emits new anchor on every version bump
- SSE doesn't double-emit when state is unchanged
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from stream_orchestrator import http_server as hs
from stream_orchestrator.session_clock import ClockAnchor, SessionClock


# ─── ClockAnchor + record() ────────────────────────────────────────────────


def test_initial_state_empty():
    sc = SessionClock()
    assert sc.anchor is None
    assert sc.version == 0


def test_record_stores_anchor_and_bumps_version():
    sc = SessionClock()
    a = ClockAnchor(
        session_id="abc",
        wall_time_at_session_t0_ms=1000000,
        sampled_at_wall_ms=1005000,
        sample_video_current_time_sec=5.0,
    )
    sc.record(a)
    assert sc.anchor is a
    assert sc.version == 1


def test_record_multiple_overwrites_latest():
    """The state holds only the most recent anchor — re-anchors supersede."""
    sc = SessionClock()
    sc.record(ClockAnchor("abc", 1000, 1000, 0.0))
    sc.record(ClockAnchor("abc", 2000, 2500, 0.5))
    assert sc.anchor.wall_time_at_session_t0_ms == 2000
    assert sc.version == 2


def test_record_across_session_ids():
    """Re-anchoring after a session rotation just overwrites — the
    consumer (word_tracker) checks session_id against its own
    current_session_id to decide if the anchor is usable."""
    sc = SessionClock()
    sc.record(ClockAnchor("old", 1000, 1000, 0.0))
    sc.record(ClockAnchor("new", 5000, 5000, 0.0))
    assert sc.anchor.session_id == "new"
    assert sc.version == 2


def test_anchor_payload_shape_for_sse():
    """The dict shape lands directly in the SSE `data:` field. word_tracker
    expects these exact keys."""
    a = ClockAnchor(
        session_id="sid",
        wall_time_at_session_t0_ms=1700000000000,
        sampled_at_wall_ms=1700000005000,
        sample_video_current_time_sec=5.0,
    )
    p = a.to_payload()
    assert set(p.keys()) == {
        "session_id",
        "wall_time_at_session_t0_ms",
        "sampled_at_wall_ms",
        "sample_video_current_time_sec",
        "wall_time_at_heygen_audio_t0_ms",
        "client_id",
        "buffer_ahead_sec",
    }
    assert p["wall_time_at_session_t0_ms"] == 1700000000000
    assert p["wall_time_at_heygen_audio_t0_ms"] is None
    assert p["client_id"] == "legacy"
    assert p["buffer_ahead_sec"] is None


def test_record_ignores_non_primary_client_until_primary_stale():
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 2000, 1.0, client_id="obs"))
    sc.record(ClockAnchor("sid", 5000, 2250, 1.2, client_id="debug-tab"))

    assert sc.anchor is not None
    assert sc.anchor.client_id == "obs"
    assert sc.version == 1


def test_record_switches_primary_after_stale_gap():
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 2000, 1.0, client_id="obs"))
    sc.record(ClockAnchor("sid", 5000, 4500, 1.2, client_id="debug-tab"))

    assert sc.anchor is not None
    assert sc.anchor.client_id == "debug-tab"
    assert sc.primary_client_id == "debug-tab"
    assert sc.version == 2


def test_record_rejects_large_backward_jump_from_primary():
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 2000, 123.8, client_id="obs"))
    sc.record(ClockAnchor("sid", 5000, 2250, 4.1, client_id="obs"))

    assert sc.anchor is not None
    assert sc.anchor.sample_video_current_time_sec == 123.8
    assert sc.version == 1


# ─── SSE generator ─────────────────────────────────────────────────────────


async def _collect_until(gen, *, predicate, timeout_sec: float = 2.0) -> list[str]:
    frames: list[str] = []
    deadline = time.monotonic() + timeout_sec
    async for frame in gen:
        frames.append(frame)
        if predicate(frames):
            return frames
        if time.monotonic() >= deadline:
            return frames
    return frames


def _anchor_payloads(frames: list[str]) -> list[dict]:
    out = []
    for f in frames:
        if "event: clock_anchor" not in f:
            continue
        for line in f.splitlines():
            if line.startswith("data: "):
                out.append(json.loads(line[len("data: "):]))
    return out


@pytest.mark.asyncio
async def test_sse_emits_initial_anchor_on_connect():
    """When a fresh subscriber connects and an anchor was already recorded,
    the connect itself fires that anchor — word_tracker can pick up
    mid-stream without waiting for the next re-anchor (10s+)."""
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 1000, 0.0))
    gen = hs._session_clock_sse(sc)
    frames = await _collect_until(
        gen,
        predicate=lambda fs: any("clock_anchor" in f for f in fs),
    )
    payloads = _anchor_payloads(frames)
    assert len(payloads) == 1
    assert payloads[0]["session_id"] == "sid"


@pytest.mark.asyncio
async def test_sse_emits_new_anchor_on_update():
    """After the first anchor is delivered, a subsequent record() fires
    a new event within one poll cycle."""
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 1000, 0.0))
    gen = hs._session_clock_sse(sc)

    init = await _collect_until(
        gen,
        predicate=lambda fs: any("clock_anchor" in f for f in fs),
    )
    assert len(_anchor_payloads(init)) == 1

    sc.record(ClockAnchor("sid", 2000, 2500, 0.5))
    after = await _collect_until(
        gen,
        predicate=lambda fs: len(_anchor_payloads(fs)) >= 1,
    )
    payloads = _anchor_payloads(after)
    assert len(payloads) == 1
    assert payloads[0]["wall_time_at_session_t0_ms"] == 2000


@pytest.mark.asyncio
async def test_sse_no_duplicate_emit_when_state_unchanged():
    """Many poll cycles, one record() — exactly one event must fire."""
    sc = SessionClock()
    sc.record(ClockAnchor("sid", 1000, 1000, 0.0))
    gen = hs._session_clock_sse(sc)
    frames = await _collect_until(
        gen,
        predicate=lambda fs: False,
        timeout_sec=1.5,
    )
    assert len(_anchor_payloads(frames)) == 1


@pytest.mark.asyncio
async def test_sse_emits_on_session_rotation():
    """A record() with a different session_id is a new event — even
    though SessionClock doesn't know about rotation semantics, the version
    bump triggers an SSE emit. word_tracker uses that to refresh its anchor."""
    sc = SessionClock()
    sc.record(ClockAnchor("first", 1000, 1000, 0.0))
    gen = hs._session_clock_sse(sc)
    init = await _collect_until(gen, predicate=lambda fs: any("clock_anchor" in f for f in fs))
    assert _anchor_payloads(init)[0]["session_id"] == "first"

    sc.record(ClockAnchor("second", 9000, 9000, 0.0))
    after = await _collect_until(gen, predicate=lambda fs: len(_anchor_payloads(fs)) >= 1)
    assert _anchor_payloads(after)[0]["session_id"] == "second"


@pytest.mark.asyncio
async def test_sse_keepalive_during_quiet_period():
    sc = SessionClock()
    saved = hs._SESSION_CLOCK_KEEPALIVE_INTERVAL_SEC
    hs._SESSION_CLOCK_KEEPALIVE_INTERVAL_SEC = 0.2
    try:
        gen = hs._session_clock_sse(sc)
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any(f.startswith(":") for f in fs),
            timeout_sec=1.2,
        )
    finally:
        hs._SESSION_CLOCK_KEEPALIVE_INTERVAL_SEC = saved
    keepalives = [f for f in frames if f.startswith(":")]
    assert len(keepalives) >= 1


@pytest.mark.asyncio
async def test_sse_exits_when_stop_event_is_set():
    sc = SessionClock()
    stop_event = asyncio.Event()
    gen = hs._session_clock_sse(sc, stop_event=stop_event)

    stop_event.set()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(gen.__anext__(), timeout=0.5)
