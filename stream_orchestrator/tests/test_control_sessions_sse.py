"""SSE tests for /control/sessions — the replacement for /current_hls polling.

The SSE path is the new primary channel for the wrapper page to learn
about session rotations. If it doesn't emit on rotation, every HeyGen
30-min session expiry kills OBS playback until a human refreshes. These
tests pin the contract:

  - on connect with a live session: one `session_change` event with the
    current (session_id, hls_url, version)
  - on rotation (supervisor.hls_version increments, current_session
    swapped): one new `session_change` event
  - no duplicate events when state is unchanged
  - keep-alive comments fire when no real events are flowing

Live-stream behavior (auto-reconnect on transport error, multi-client
fan-out) is browser-side or trivially derived from these unit-level
guarantees.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from stream_orchestrator.http_server import _control_sessions_sse


# ─── Test-local supervisor stand-in ────────────────────────────────────────


class _FakeSession:
    def __init__(self, *, stream_id: str, hls_url: str, status: str = "streaming"):
        self.stream_id = stream_id
        self.hls_url = hls_url
        self.last_status = status


class _FakeSupervisor:
    """Minimal stand-in. The SSE generator reads three things:
    `current_session`, `hls_version`, and `_stop`. Everything else is
    irrelevant."""

    def __init__(self):
        self.current_session: _FakeSession | None = None
        self.hls_version: int = 0
        self._stop: asyncio.Event = asyncio.Event()


async def _collect_until(gen, *, predicate, timeout_sec: float = 2.0) -> list[str]:
    """Pull frames from the async generator until `predicate(frames)` returns
    True or the timeout elapses. Returns whatever frames were collected.

    The SSE generator uses asyncio.wait_for with supervisor._stop; we let
    the real event loop drive it (no fake time), with a tight timeout so a
    bug doesn't hang the test."""
    frames: list[str] = []
    deadline = time.monotonic() + timeout_sec
    async for frame in gen:
        frames.append(frame)
        if predicate(frames):
            return frames
        if time.monotonic() >= deadline:
            return frames
    return frames


def _session_change_payloads(frames: list[str]) -> list[dict]:
    """Extract just the JSON payloads from `session_change` events.
    Ignores keep-alive comments (`:` frames) and other event types."""
    payloads = []
    for f in frames:
        if "event: session_change" not in f:
            continue
        for line in f.splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[len("data: "):]))
    return payloads


# ─── Tests ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_emits_initial_session_change_on_connect_when_session_is_up():
    """The wrapper relies on receiving the current session immediately on
    connect — otherwise the page renders blank until the next rotation."""
    sup = _FakeSupervisor()
    sup.current_session = _FakeSession(
        stream_id="abc123",
        hls_url="https://stream.heygen.com/hls.m3u8?Token=alpha",
    )
    sup.hls_version = 7

    gen = _control_sessions_sse(sup)
    try:
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
        )
    finally:
        sup._stop.set()

    payloads = _session_change_payloads(frames)
    assert len(payloads) == 1
    assert payloads[0] == {
        "session_id": "abc123",
        "hls_url": "https://stream.heygen.com/hls.m3u8?Token=alpha",
        "version": 7,
    }


@pytest.mark.asyncio
async def test_emits_new_session_change_when_supervisor_rotates():
    """The actual reason this endpoint exists. After the first event, swap
    the supervisor's session + bump hls_version. A second event must fire
    within one poll cycle."""
    sup = _FakeSupervisor()
    sup.current_session = _FakeSession(stream_id="first", hls_url="https://h/1")
    sup.hls_version = 1

    gen = _control_sessions_sse(sup)
    try:
        # Wait for the initial event.
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
        )
        assert len(_session_change_payloads(frames)) == 1

        # Rotate the supervisor's session.
        sup.current_session = _FakeSession(stream_id="second", hls_url="https://h/2")
        sup.hls_version = 2

        # Pull frames until we see the second session_change.
        frames2 = await _collect_until(
            gen,
            predicate=lambda fs: len(_session_change_payloads(fs)) >= 1,
        )
    finally:
        sup._stop.set()

    payloads_after_rotation = _session_change_payloads(frames2)
    assert len(payloads_after_rotation) == 1
    assert payloads_after_rotation[0] == {
        "session_id": "second",
        "hls_url": "https://h/2",
        "version": 2,
    }


@pytest.mark.asyncio
async def test_no_duplicate_session_change_when_state_is_unchanged():
    """The generator polls supervisor.hls_version every ~500ms. Across many
    poll cycles with no rotation, only ONE session_change event must fire.
    Otherwise the wrapper would tear down + re-attach hls.js on every
    cycle and never play."""
    sup = _FakeSupervisor()
    sup.current_session = _FakeSession(stream_id="quiet", hls_url="https://h/q")
    sup.hls_version = 5

    gen = _control_sessions_sse(sup)
    try:
        # Run for ~1.5s — three poll cycles. Should produce exactly one event.
        frames = await _collect_until(
            gen,
            predicate=lambda fs: False,   # never satisfied → drains until timeout
            timeout_sec=1.5,
        )
    finally:
        sup._stop.set()

    payloads = _session_change_payloads(frames)
    assert len(payloads) == 1, f"expected 1 event, got {len(payloads)}: {payloads}"


@pytest.mark.asyncio
async def test_waits_quietly_when_no_session_then_emits_when_one_appears():
    """Cold-start: supervisor has no session yet. The generator must not
    emit a session_change with null fields. Once a session comes up, the
    event fires."""
    sup = _FakeSupervisor()
    sup.current_session = None  # no session at start

    gen = _control_sessions_sse(sup)
    try:
        # Collect for ~0.8s. With no session, no session_change events
        # should fire (keep-alive comments may appear, but they don't
        # contain "event: session_change").
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
            timeout_sec=0.8,
        )
        assert _session_change_payloads(frames) == []

        # Now bring up a session.
        sup.current_session = _FakeSession(stream_id="warmed", hls_url="https://h/w")
        sup.hls_version = 1

        frames2 = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
        )
    finally:
        sup._stop.set()

    payloads = _session_change_payloads(frames2)
    assert len(payloads) == 1
    assert payloads[0]["session_id"] == "warmed"


@pytest.mark.asyncio
async def test_skips_session_when_status_is_not_streaming():
    """A session object can exist before the bootstrap finishes (`status` is
    "warming" / "creating" / etc.). The generator must wait until status
    transitions to "streaming" before announcing."""
    sup = _FakeSupervisor()
    sup.current_session = _FakeSession(
        stream_id="pending",
        hls_url="https://h/p",
        status="warming",
    )
    sup.hls_version = 1

    gen = _control_sessions_sse(sup)
    try:
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
            timeout_sec=0.8,
        )
        # No events while pending.
        assert _session_change_payloads(frames) == []

        # Promote to streaming. Next poll should announce.
        sup.current_session.last_status = "streaming"

        frames2 = await _collect_until(
            gen,
            predicate=lambda fs: any("event: session_change" in f for f in fs),
        )
    finally:
        sup._stop.set()

    payloads = _session_change_payloads(frames2)
    assert len(payloads) == 1
    assert payloads[0]["session_id"] == "pending"


@pytest.mark.asyncio
async def test_keepalive_comment_fires_during_quiet_periods():
    """The keep-alive comment exists so OBS Browser Source CEF and any
    intermediate proxies don't time out the SSE connection during long
    quiet stretches. We test by lowering the keep-alive interval via
    monkeypatching and verifying a `:` frame fires."""
    from stream_orchestrator import http_server as hs

    sup = _FakeSupervisor()
    sup.current_session = _FakeSession(stream_id="quiet", hls_url="https://h/q")
    sup.hls_version = 1

    # Drop the keep-alive interval so the test runs fast.
    saved = hs._CONTROL_SESSIONS_KEEPALIVE_INTERVAL_SEC
    hs._CONTROL_SESSIONS_KEEPALIVE_INTERVAL_SEC = 0.2
    try:
        gen = _control_sessions_sse(sup)
        try:
            frames = await _collect_until(
                gen,
                predicate=lambda fs: any(f.startswith(":") for f in fs),
                timeout_sec=1.5,
            )
        finally:
            sup._stop.set()
    finally:
        hs._CONTROL_SESSIONS_KEEPALIVE_INTERVAL_SEC = saved

    keepalives = [f for f in frames if f.startswith(":")]
    assert len(keepalives) >= 1
