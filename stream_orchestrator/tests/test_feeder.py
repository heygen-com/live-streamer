import asyncio
import time
from types import SimpleNamespace

import pytest

from stream_orchestrator.feeder import PlaceholderFeeder


class FakeSession:
    def __init__(self, *, status: str = "streaming") -> None:
        self.stream_id = "stream-1"
        self.last_status = status
        self.last_push_at_monotonic = time.monotonic() - 30.0
        self.finalized = False
        self.appended: list[str] = []
        self.appended_event = asyncio.Event()
        self.append_count = 0
        self.cumulative_speech_seconds = 0.0

    def runway_sec(self, now_mono: float | None = None) -> float:
        # Starved session shape. In paused external-producer mode this must
        # still not cause Module 1 to append filler.
        return 8.0

    async def append_text(self, text: str) -> int:
        self.appended.append(text)
        self.append_count += 1
        self.last_push_at_monotonic = time.monotonic()
        self.appended_event.set()
        return len(text.encode("utf-8"))


@pytest.mark.asyncio
async def test_paused_feeder_never_pushes_keepalive_when_external_producer_owns_speech() -> None:
    session = FakeSession()
    cfg = SimpleNamespace(
        max_silent_sec=1.0,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
    )
    feeder = PlaceholderFeeder(session, iter(["small filler sentence."] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    try:
        await asyncio.wait_for(session.appended_event.wait(), timeout=0.6)
    except asyncio.TimeoutError:
        pass
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == []


@pytest.mark.asyncio
async def test_paused_feeder_skips_appends_when_runway_is_healthy() -> None:
    """Critical: paused feeder must not fire when runway is already high.

    Otherwise the buffer grows unboundedly while the showrunner is
    slow to connect — observed live with runway climbing past 200s
    in a few minutes — and the showrunner's pusher then never sees
    runway drop below its push gate.
    """

    class HighRunwaySession(FakeSession):
        def runway_sec(self, now_mono: float | None = None) -> float:
            return 200.0  # well above target_low_sec=30.0

    session = HighRunwaySession()
    # Override the default 30s-of-prior-silence so we're testing the
    # runway-exhaustion trigger in isolation. With the default we'd
    # immediately trip the silence floor regardless of runway.
    session.last_push_at_monotonic = time.monotonic()
    cfg = SimpleNamespace(
        max_silent_sec=0.2,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
    )
    feeder = PlaceholderFeeder(session, iter(["skip me"] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    # Wait well beyond max_silent_sec so we know the gate had time
    # to fire if it was going to.
    try:
        await asyncio.wait_for(session.appended_event.wait(), timeout=0.6)
    except asyncio.TimeoutError:
        pass
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == []


@pytest.mark.asyncio
async def test_paused_feeder_does_not_push_keepalive_via_silence_floor() -> None:
    """External-producer mode must leave speech ownership entirely to showrunner."""

    class HighRunwayLongPushSession(FakeSession):
        def runway_sec(self, now_mono: float | None = None) -> float:
            return 45.0  # plenty of runway — runway-exhaustion trigger CANNOT fire

    session = HighRunwayLongPushSession()
    cfg = SimpleNamespace(
        max_silent_sec=15.0,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
    )
    feeder = PlaceholderFeeder(session, iter(["should not be used"] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    try:
        await asyncio.wait_for(session.appended_event.wait(), timeout=0.6)
    except asyncio.TimeoutError:
        pass
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == []


@pytest.mark.asyncio
async def test_paused_feeder_pushes_one_bootstrap_continuation_before_streaming() -> None:
    session = FakeSession(status="pending")
    cfg = SimpleNamespace(
        max_silent_sec=1.0,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
        bootstrap_continuation_text="still getting the first page ready.",
        bootstrap_continuation_silence_sec=0.2,
    )
    feeder = PlaceholderFeeder(session, iter(["bootstrap filler sentence."] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    try:
        await asyncio.wait_for(session.appended_event.wait(), timeout=0.6)
    except asyncio.TimeoutError:
        pass
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == ["still getting the first page ready."]


@pytest.mark.asyncio
async def test_paused_feeder_bootstrap_continuation_fires_only_once() -> None:
    session = FakeSession(status="pending")
    cfg = SimpleNamespace(
        max_silent_sec=1.0,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
        bootstrap_continuation_text="one bootstrap bridge.",
        bootstrap_continuation_silence_sec=0.1,
    )
    feeder = PlaceholderFeeder(session, iter(["unused"] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    try:
        await asyncio.sleep(0.45)
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == ["one bootstrap bridge."]


@pytest.mark.asyncio
async def test_paused_feeder_waits_until_configured_bootstrap_continuation_threshold() -> None:
    session = FakeSession(status="pending")
    session.last_push_at_monotonic = time.monotonic() - 26.0
    cfg = SimpleNamespace(
        max_silent_sec=1.0,
        target_low_sec=30.0,
        target_high_sec=45.0,
        warmup_cap_sec=60.0,
        bootstrap_continuation_text="not yet.",
        bootstrap_continuation_silence_sec=27.0,
    )
    feeder = PlaceholderFeeder(session, iter(["unused"] * 10), cfg)

    feeder.pause()
    task = asyncio.create_task(feeder.run())
    try:
        await asyncio.wait_for(session.appended_event.wait(), timeout=0.3)
    except asyncio.TimeoutError:
        pass
    finally:
        feeder.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert session.appended == []
