"""Session marks itself remote_gone on a 404 'session not found' (2026-06-04).

HeyGen can destroy a session mid-run (it returns 404 'Streaming session not
found' on append/finalize) while GET-status still reports 'streaming' — a
zombie. The starvation watchdog then finalize-loops on the dead session forever
and the show freezes on placeholder until a manual M1 restart. The fix: ANY
append/finalize 404 sets `session.remote_gone`, which the steady poller reads to
return terminal -> the supervisor's recovery chain opens a fresh session. All
append paths (feeder, /producer/push_segment, watchdog finalize) funnel through
`_push`, so one catch covers them all.
"""

from __future__ import annotations

import pytest

from stream_orchestrator.client import ApiError
from stream_orchestrator.session import Session


class _FakeClient:
    def __init__(self, exc: Exception | None = None):
        self._exc = exc
        self.calls = 0

    async def append_text_delta(self, stream_id: str, delta: str, final: bool = False) -> int:
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return 100


@pytest.mark.asyncio
async def test_push_404_marks_session_remote_gone_and_reraises():
    sess = Session.new("sess-x", max_session_time_sec=3600)
    sess.bind_client(_FakeClient(ApiError(404, "resource_not_found", "Streaming session not found: sess-x", {})))
    assert sess.remote_gone is False
    with pytest.raises(ApiError):
        await sess.append_text("hello world")
    assert sess.remote_gone is True


@pytest.mark.asyncio
async def test_finalize_404_also_marks_remote_gone():
    # The watchdog finalizes via append_text("", final=True) — same _push path.
    sess = Session.new("sess-f", max_session_time_sec=3600)
    sess.bind_client(_FakeClient(ApiError(404, "resource_not_found", "Streaming session not found: sess-f", {})))
    with pytest.raises(ApiError):
        await sess.append_text("", final=True)
    assert sess.remote_gone is True


@pytest.mark.asyncio
async def test_push_non_404_error_does_not_mark_remote_gone():
    sess = Session.new("sess-y", max_session_time_sec=3600)
    sess.bind_client(_FakeClient(ApiError(500, "server_error", "boom", {})))
    with pytest.raises(ApiError):
        await sess.append_text("hello world")
    assert sess.remote_gone is False


@pytest.mark.asyncio
async def test_push_success_leaves_remote_gone_false():
    sess = Session.new("sess-z", max_session_time_sec=3600)
    sess.bind_client(_FakeClient(None))
    await sess.append_text("hello world")
    assert sess.remote_gone is False
