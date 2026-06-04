"""Bootstrap PROVISION-milestone deadline (2026-06-01).

A session that froze-then-rotated into a dead replacement sat
status=pending/has_hls=false for 73s and only abandoned at the 180s
bootstrap_timeout — real dead-air. The poller now abandons at the much shorter
hls_provision_deadline_sec so it fails fast into the bootstrap-failure breaker.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from stream_orchestrator.poller import BootstrapTimeout, StatusPoller


def _status(status: str, hls_url=None):
    return SimpleNamespace(status=status, hls_url=hls_url, error_message=None, end_reason=None)


class _FakeSession:
    def __init__(self, stream_id: str = "sess-1"):
        self.stream_id = stream_id
        self.started_at_monotonic = time.monotonic()
        self.last_status = "pending"
        self.remote_gone = False

    def observe_status(self, status, *, hls_url, error_message, end_reason) -> bool:
        self.last_status = status
        return True


@pytest.mark.asyncio
async def test_run_steady_returns_terminal_when_session_remote_gone():
    """A session flagged remote_gone (an append/finalize already got a 404
    'session not found') must make the steady poller RETURN — terminal — so the
    supervisor's recovery chain opens a fresh session. It must NOT wait on
    get_session_status (which can still lie 'streaming' in the HeyGen zombie
    state). Regression for the 2026-06-04 watchdog finalize-loop freeze."""
    polled = {"n": 0}

    class _Client:
        async def get_session_status(self, stream_id):
            polled["n"] += 1
            return _status("streaming")  # zombie: remote is gone but status lies

    sess = _FakeSession()
    sess.remote_gone = True
    cfg = SimpleNamespace(steady_poll_sec=5.0, bootstrap_timeout_sec=180.0, hls_provision_deadline_sec=60.0)
    poller = StatusPoller(sess, _Client(), cfg)

    await asyncio.wait_for(poller.run_steady(), timeout=1.0)  # returns promptly, not after 5s
    assert polled["n"] == 0  # short-circuited before ever polling the lying status


@pytest.mark.asyncio
async def test_wait_for_streaming_abandons_at_hls_provision_deadline():
    """A never-provisions session (status=pending, has_hls=false forever) is
    abandoned at hls_provision_deadline_sec — NOT the full bootstrap_timeout_sec —
    raising BootstrapTimeout so it counts toward the breaker."""
    polls = {"n": 0}

    class _Client:
        async def get_session_status(self, stream_id):
            polls["n"] += 1
            return _status("pending", hls_url=None)

    cfg = SimpleNamespace(bootstrap_timeout_sec=180.0, hls_provision_deadline_sec=0.5)
    poller = StatusPoller(_FakeSession(), _Client(), cfg)

    t0 = asyncio.get_event_loop().time()
    with pytest.raises(BootstrapTimeout) as ei:
        await poller.wait_for_streaming()
    elapsed = asyncio.get_event_loop().time() - t0

    assert "PROVISION HLS" in str(ei.value)
    assert 0.5 <= elapsed < 5.0          # ~the provision deadline, NOT ~180s
    assert polls["n"] <= 5               # didn't poll for the full bootstrap timeout


@pytest.mark.asyncio
async def test_wait_for_streaming_provisioned_session_is_not_abandoned():
    """Once has_hls appears within the deadline, the short deadline stops
    applying — a provisioned-but-slow-to-stream session is NOT abandoned; it
    returns when it reaches 'streaming'."""
    seq = [
        _status("pending", hls_url=None),                       # poll 1: not yet
        _status("pending", hls_url="https://hls/x.m3u8"),       # poll 2: PROVISIONED
        _status("streaming", hls_url="https://hls/x.m3u8"),     # poll 3: streaming
    ]
    calls = {"i": 0}

    class _Client:
        async def get_session_status(self, stream_id):
            i = min(calls["i"], len(seq) - 1)
            calls["i"] += 1
            return seq[i]

    # Deadline (5s) comfortably exceeds the ~0.5s to poll 2 where HLS appears,
    # so the provision milestone is met and the session is allowed to stream.
    cfg = SimpleNamespace(bootstrap_timeout_sec=180.0, hls_provision_deadline_sec=5.0)
    poller = StatusPoller(_FakeSession(), _Client(), cfg)

    await asyncio.wait_for(poller.wait_for_streaming(), timeout=10.0)  # returns, no raise
    assert calls["i"] >= 3                                             # got past provisioning to streaming


def test_notify_operator_best_effort_without_webhook(monkeypatch):
    """The breaker's Discord alert is best-effort: no webhook configured →
    returns False and never raises (an alert must not crash the supervisor)."""
    from stream_orchestrator.notify import notify_operator
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    assert notify_operator("title", "body") is False
