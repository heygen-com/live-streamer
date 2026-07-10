"""Supervisor outer-loop recovery tests.

Currently covers exactly one path: Bug 3 (TransientError raised during
bootstrap is converted to BootstrapTimeout at the call site so the existing
bootstrap-failure-cap + backoff applies). See PHASE_3_DESIGN.md §10.

The bulk of the supervisor's recovery code paths (steady-state SessionDeath,
classification by signal, /current_hls swap on success) are validated by the
live kill-test in PHASE_3_DESIGN.md §5 — unit-testing asyncio.wait choreography
fights the framework more than it earns its keep. This file holds only the
pieces that can't be exercised on the live API (Bug 3 specifically requires
mid-bootstrap network exhaustion, which we can't reliably trigger on canary).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from stream_orchestrator.client import TransientError
from stream_orchestrator.poller import BootstrapTimeout
import stream_orchestrator.supervisor as supervisor_module
from stream_orchestrator.supervisor import SessionDeath, SessionSupervisor


@dataclass
class _FakeCfg:
    """Minimal config stand-in. Carries only the fields the outer recovery
    loop reads when _open_session raises before producing a session."""

    max_consecutive_bootstrap_failures: int = 1
    bootstrap_backoff_cap_sec: float = 0.01
    # Read by the bootstrap-exhausted Discord alert (2026-06-01).
    hls_provision_deadline_sec: float = 20.0
    # Padding fields — supervisor.__init__ doesn't read these, but kept here
    # so the type structurally matches stream_orchestrator.config.Config.
    avatar_id: str = "test-avatar"
    voice_id: str = "test-voice"
    seed_text: str = "test seed"
    max_session_time_sec: int = 3600
    external_producer_mode_on_start: bool = False


class _FakeSentenceSource:
    def __iter__(self):
        return self

    def __next__(self) -> str:
        return "unused"

    def clear_queue(self) -> int:
        return 0


async def test_bootstrap_transient_error_converted_and_counted_against_cap():
    """Bug 3: TransientError raised by _open_session must be handled by the
    same path as BootstrapTimeout — count toward consecutive_bootstrap_failures,
    trigger backoff, raise bootstrap_exhausted on cap. If the conversion is
    missing, the TransientError propagates immediately on the first failure
    (so open_call_count would be 1, not max+1) and pytest.raises sees the
    wrong exception type.
    """
    cfg = _FakeCfg(max_consecutive_bootstrap_failures=1, bootstrap_backoff_cap_sec=0.01)
    client = MagicMock()
    persistence = AsyncMock()
    sentences = _FakeSentenceSource()

    supervisor = SessionSupervisor(cfg, client, sentences, persistence)

    open_call_count = 0

    async def fake_open(session_index: int) -> None:
        nonlocal open_call_count
        open_call_count += 1
        # Raise BEFORE setting self._current — matches the "network died
        # during create" sub-case where no session object exists yet.
        raise TransientError(f"simulated network exhaustion #{open_call_count}")

    # Replace the bound method with our fake (it doesn't expect self because
    # we're assigning a plain async function to the instance attribute).
    supervisor._open_session = fake_open  # type: ignore[method-assign]

    # max=1 means: attempt 1 → counter=1 (not > 1, retry with backoff);
    # attempt 2 → counter=2 (> 1, log exhausted, re-raise the BootstrapTimeout
    # that was just constructed from the converted TransientError).
    with pytest.raises(BootstrapTimeout) as exc_info:
        await supervisor.run()

    # The exception chain must trace back to TransientError — proves the
    # conversion happened at the call site, not a coincidence elsewhere.
    assert isinstance(exc_info.value.__cause__, TransientError), (
        f"expected BootstrapTimeout chained from TransientError, "
        f"got chain: {exc_info.value.__cause__!r}"
    )

    # max+1 attempts before exhaustion. If the fix is absent, this is 1.
    assert open_call_count == cfg.max_consecutive_bootstrap_failures + 1, (
        f"expected {cfg.max_consecutive_bootstrap_failures + 1} _open_session "
        f"calls before exhaustion, got {open_call_count}"
    )


async def test_bootstrap_timeout_unchanged_by_bug_3_fix():
    """Regression guard: the original BootstrapTimeout path must still
    flow through the same handler. A direct BootstrapTimeout raised from
    _open_session should produce the same call-count and exception-type
    behavior as the TransientError-converted path."""
    cfg = _FakeCfg(max_consecutive_bootstrap_failures=1, bootstrap_backoff_cap_sec=0.01)
    client = MagicMock()
    persistence = AsyncMock()
    sentences = _FakeSentenceSource()

    supervisor = SessionSupervisor(cfg, client, sentences, persistence)

    open_call_count = 0

    async def fake_open(session_index: int) -> None:
        nonlocal open_call_count
        open_call_count += 1
        raise BootstrapTimeout(f"simulated bootstrap timeout #{open_call_count}")

    supervisor._open_session = fake_open  # type: ignore[method-assign]

    with pytest.raises(BootstrapTimeout):
        await supervisor.run()

    assert open_call_count == cfg.max_consecutive_bootstrap_failures + 1


async def test_external_producer_idle_timeout_recovers():
    """External-producer mode must recover after idle timeout.

    The showrunner should prevent this path by force-pushing before producer
    silence reaches danger. If it still happens, M1 should rotate sessions
    instead of ending the whole stream process.
    """
    cfg = _FakeCfg(external_producer_mode_on_start=True)
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    open_call_count = 0
    teardown_reasons: list[str] = []

    async def fake_open(session_index: int) -> None:
        nonlocal open_call_count
        open_call_count += 1

    async def fake_run_until_terminal() -> None:
        if open_call_count > 1:
            supervisor.stop()
            return
        raise SessionDeath(
            prev_stream_id="stream-1",
            prev_last_status="completed",
            prev_end_reason="idle_timeout",
            signal="poller_terminal",
            reason="idle_timeout",
            lifetime_sec=45.0,
        )

    async def fake_teardown(end_reason: str) -> None:
        teardown_reasons.append(end_reason)

    supervisor._open_session = fake_open  # type: ignore[method-assign]
    supervisor._run_until_terminal = fake_run_until_terminal  # type: ignore[method-assign]
    supervisor._teardown_current = fake_teardown  # type: ignore[method-assign]

    await supervisor.run()

    assert open_call_count == 2
    assert teardown_reasons == ["idle_timeout"]


async def test_teardown_uses_cancel_fallback_when_final_fails():
    """Unlimited-idle sessions must not linger if final:true cannot be sent."""
    cfg = _FakeCfg()
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    class FakeSession:
        stream_id = "stream-cancel"
        last_status = "streaming"
        hls_url = "https://stream.heygen.com/hls/v1/test.m3u8"
        finalized = False
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0

        def __init__(self) -> None:
            self.cancelled = False

        async def append_text(self, delta: str, final: bool = False) -> int:
            raise RuntimeError("final endpoint unavailable")

        async def cancel(self) -> bool:
            self.cancelled = True
            self.finalized = True
            return True

        def age_sec(self) -> float:
            return 12.0

    session = FakeSession()
    supervisor._current = session  # type: ignore[assignment]

    await supervisor._teardown_current(end_reason="supervisor_exit")

    assert session.cancelled is True
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_teardown_cancels_when_final_accepts_but_session_stays_streaming(monkeypatch):
    """Dedicated-queue restarts need a hard release of the single host.

    `final:true` can be accepted while the session still reports streaming for
    a bit. On supervisor exit, do not leave that session occupying the queue;
    cancel after a short terminal-status grace window.
    """
    monkeypatch.setattr(supervisor_module, "_TEARDOWN_FINAL_GRACE_SEC", 0.01)
    monkeypatch.setattr(supervisor_module, "_TEARDOWN_FINAL_POLL_SEC", 0.001)

    cfg = _FakeCfg()
    client = MagicMock()
    client.get_session_status = AsyncMock(
        return_value=SimpleNamespace(
            status="streaming",
            hls_url=None,
            error_message=None,
            end_reason=None,
        )
    )
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    class FakeSession:
        stream_id = "stream-still-running"
        last_status = "streaming"
        hls_url = "https://stream.heygen.com/hls/v1/still-running.m3u8"
        finalized = False
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0

        def __init__(self) -> None:
            self.cancelled = False
            self.final_posts = 0

        async def append_text(self, delta: str, final: bool = False) -> int:
            assert delta == ""
            assert final is True
            self.final_posts += 1
            self.finalized = True
            return 123

        async def cancel(self) -> bool:
            self.cancelled = True
            return True

        def observe_status(self, status, *, hls_url, error_message, end_reason) -> bool:
            self.last_status = status
            return True

        def age_sec(self) -> float:
            return 12.0

    session = FakeSession()
    supervisor._current = session  # type: ignore[assignment]

    await supervisor._teardown_current(end_reason="supervisor_exit")

    assert session.final_posts == 1
    assert session.cancelled is True
    client.get_session_status.assert_awaited()
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_teardown_pending_session_skips_final_and_cancels_directly():
    """Bootstrap-time teardown must not try `final:true` on a pending session.

    A `status=pending` session has no HLS playlist and the /text endpoint may
    not accept appends yet. Going through final-then-fallback wastes a 3s
    timeout per attempt and leaves the server-side session orphaned. The
    cleanup must call /cancel directly when the session never reached
    streaming.
    """
    cfg = _FakeCfg()
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    class FakeSession:
        stream_id = "stream-pending"
        last_status = "pending"
        hls_url = None
        finalized = False
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0
        end_reason: str | None = None

        def __init__(self) -> None:
            self.final_posts = 0
            self.cancelled = False

        async def append_text(self, delta: str, final: bool = False) -> int:
            self.final_posts += 1
            return 0

        async def cancel(self) -> bool:
            self.cancelled = True
            self.finalized = True
            return True

        def age_sec(self) -> float:
            return 12.0

    session = FakeSession()
    supervisor._current = session  # type: ignore[assignment]

    await supervisor._teardown_current(end_reason="supervisor_cancelled")

    # Pending session: never attempt final, just /cancel.
    assert session.final_posts == 0
    assert session.cancelled is True
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_teardown_on_session_death_cancels_remote_not_orphaned():
    """Regression: a session DEATH must release the remote HeyGen session.

    A streaming session that dies (feeder_transient_exhausted, poller_api_error,
    unknown, …) is torn down via the recovery path with end_reason = the death
    reason. The old code only ran cleanup for {supervisor_exit,
    supervisor_cancelled, bootstrap_timeout}, so a death fell through and the
    remote workflow was ORPHANED — burning GPU on the shared single-session
    account until idle timeout. The teardown must now /cancel on any death, and
    must NOT waste the final-flush grace window on an already-broken session.
    """
    cfg = _FakeCfg()
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    class FakeSession:
        stream_id = "stream-died"
        last_status = "streaming"                       # was live when it died
        hls_url = "https://stream.heygen.com/hls/v1/died.m3u8"
        finalized = False
        remote_gone = False                             # remote is NOT known-gone → must cancel
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0
        end_reason: str | None = None

        def __init__(self) -> None:
            self.final_posts = 0
            self.cancelled = False

        async def append_text(self, delta: str, final: bool = False) -> int:
            self.final_posts += 1
            return 0

        async def cancel(self) -> bool:
            self.cancelled = True
            self.finalized = True
            return True

        def age_sec(self) -> float:
            return 300.0

    session = FakeSession()
    supervisor._current = session  # type: ignore[assignment]

    await supervisor._teardown_current(end_reason="feeder_transient_exhausted")

    # Death → straight to /cancel (release the slot), no final-flush grace.
    assert session.cancelled is True, "remote session must be /cancelled on death, not orphaned"
    assert session.final_posts == 0, "a dead session must not waste the final-flush grace window"
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_teardown_skips_cancel_when_remote_already_gone():
    """The inverse guard: if the remote is already gone (404 latch) there's
    nothing to release, so skip the redundant /cancel."""
    cfg = _FakeCfg()
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    class FakeSession:
        stream_id = "stream-gone"
        last_status = "streaming"
        hls_url = "https://stream.heygen.com/hls/v1/gone.m3u8"
        finalized = False
        remote_gone = True                              # 404 latch already tripped
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0
        end_reason: str | None = None

        def __init__(self) -> None:
            self.final_posts = 0
            self.cancelled = False

        async def append_text(self, delta: str, final: bool = False) -> int:
            self.final_posts += 1
            return 0

        async def cancel(self) -> bool:
            self.cancelled = True
            self.finalized = True
            return True

        def age_sec(self) -> float:
            return 300.0

    session = FakeSession()
    supervisor._current = session  # type: ignore[assignment]

    await supervisor._teardown_current(end_reason="feeder_api_error")

    assert session.cancelled is False, "no /cancel when the remote is already gone"
    assert session.final_posts == 0
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_cancellation_during_bootstrap_still_cancels_heygen_session():
    """SIGINT/stop while a session is mid-bootstrap must reach HeyGen /cancel.

    Reproduces: user presses Ctrl-C while M1's StatusPoller is still seeing
    `status=pending` ticks. __main__ then calls sup_task.cancel(), which
    raises CancelledError inside _open_session's bootstrap wait. Without
    a try/finally + shielded teardown in `run`, the CancelledError exits
    the supervisor without touching `_teardown_current`, leaving the HeyGen
    session pending server-side forever.

    The fix: run() has a finally that calls `_safe_teardown_current` even
    on cancellation, and the teardown is shielded so the /cancel HTTP call
    survives the outer cancellation.
    """
    cfg = _FakeCfg(max_consecutive_bootstrap_failures=3, bootstrap_backoff_cap_sec=0.01)
    client = MagicMock()
    persistence = AsyncMock()
    supervisor = SessionSupervisor(cfg, client, _FakeSentenceSource(), persistence)

    cancel_calls: list[str] = []

    class FakeSession:
        stream_id = "stream-bootstrap-pending"
        last_status = "pending"
        hls_url = None
        finalized = False
        append_count = 0
        bytes_pushed_by_us = 0
        cumulative_speech_seconds = 0.0
        end_reason: str | None = None

        async def append_text(self, delta: str, final: bool = False) -> int:
            raise AssertionError("pending session must not receive final=true")

        async def cancel(self) -> bool:
            cancel_calls.append(self.stream_id)
            self.finalized = True
            return True

        def age_sec(self) -> float:
            return 1.0

    bootstrap_started = asyncio.Event()

    async def fake_open(session_index: int) -> None:
        # Mimic the real _open_session: expose self._current as soon as the
        # API returns a stream_id, BEFORE bootstrap finishes. This is the
        # window where Ctrl-C catches a pending session.
        supervisor._current = FakeSession()  # type: ignore[assignment]
        bootstrap_started.set()
        # Block until cancelled, simulating a slow HeyGen warmup.
        await asyncio.Event().wait()

    supervisor._open_session = fake_open  # type: ignore[method-assign]

    sup_task = asyncio.create_task(supervisor.run(), name="supervisor-under-test")

    await asyncio.wait_for(bootstrap_started.wait(), timeout=1.0)

    # Simulate __main__'s SIGINT path: cooperative stop + hard cancel.
    supervisor.stop()
    sup_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sup_task

    # The fix is proven by exactly this: session.cancel() ran despite the
    # CancelledError flowing out of run(). Pre-fix, this list is empty.
    assert cancel_calls == ["stream-bootstrap-pending"], (
        f"expected pending session to be /cancelled during shutdown, got cancel_calls={cancel_calls}"
    )
    assert supervisor.current_session is None
    persistence.record_session_end.assert_awaited_once()


async def test_bootstrap_exhausted_fires_discord_alert(monkeypatch):
    """When the bootstrap breaker trips (consecutive provision/bootstrap failures
    exceed max), the supervisor fires the operator Discord alert via notify.py —
    'HeyGen can't provision a session' is the 24/7 page the operator needs."""
    import stream_orchestrator.notify as notify_module

    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        notify_module, "notify_operator",
        lambda title, body, **kw: alerts.append((title, body)) or True,
    )

    cfg = _FakeCfg(max_consecutive_bootstrap_failures=1, bootstrap_backoff_cap_sec=0.01)
    supervisor = SessionSupervisor(cfg, MagicMock(), _FakeSentenceSource(), AsyncMock())

    async def fake_open(session_index: int) -> None:
        raise BootstrapTimeout(f"did not PROVISION HLS within 20s (#{session_index})")

    supervisor._open_session = fake_open  # type: ignore[method-assign]

    with pytest.raises(BootstrapTimeout):
        await supervisor.run()

    assert len(alerts) == 1, f"expected exactly one Discord alert on exhaustion, got {len(alerts)}"
    title, body = alerts[0]
    assert "provisioning" in title.lower() or "provision" in title.lower()
    assert "PROVISION HLS" in body          # carries the last error
