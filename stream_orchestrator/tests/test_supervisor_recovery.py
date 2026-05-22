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

from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest

from stream_orchestrator.client import TransientError
from stream_orchestrator.poller import BootstrapTimeout
from stream_orchestrator.supervisor import SessionDeath, SessionSupervisor


@dataclass
class _FakeCfg:
    """Minimal config stand-in. Carries only the fields the outer recovery
    loop reads when _open_session raises before producing a session."""

    max_consecutive_bootstrap_failures: int = 1
    bootstrap_backoff_cap_sec: float = 0.01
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


async def test_external_producer_idle_timeout_does_not_auto_recover():
    """No-keepalive mode should not burn canary concurrency on idle timeout.

    If showrunner starves the stream, the existing session is already terminal.
    Creating a replacement immediately caused the observed 429 (workspace
    concurrency 3/3) loop.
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
        if open_call_count > 1:
            raise AssertionError("idle_timeout should not open a replacement session in external producer mode")

    async def fake_run_until_terminal() -> None:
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

    assert open_call_count == 1
    assert teardown_reasons == ["idle_timeout"]
