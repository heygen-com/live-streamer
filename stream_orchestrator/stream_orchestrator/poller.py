"""StatusPoller — polls GET /v3/avatar-realtime/{stream_id} and reports back.

Two cadences:
  * bootstrap: 500ms → 750ms → 1.0s → 1.5s → 2.0s (cap), until status="streaming"
                or bootstrap_timeout_sec elapses.
  * steady-state: every `steady_poll_sec` seconds, indefinitely.

Phase 1: the supervisor reads `session.last_status` directly. The poller does
not currently emit events for status transitions — `Session.observe_status`
logs the transition itself. Phase 3 will route status changes through the
supervisor's event queue so death recovery can react instantly.
"""

from __future__ import annotations

import asyncio
import logging

from .client import ApiClient, ApiError, TransientError
from .config import Config
from .session import Session


logger = logging.getLogger(__name__)


# Bootstrap poll backoff ladder (seconds). Caps at 2s.
_BOOTSTRAP_LADDER = (0.5, 0.75, 1.0, 1.5, 2.0)


class BootstrapTimeout(Exception):
    """Session never reached `streaming` within bootstrap_timeout_sec."""


class StatusPoller:
    def __init__(self, session: Session, client: ApiClient, cfg: Config):
        self._session = session
        self._client = client
        self._cfg = cfg
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def wait_for_streaming(self) -> None:
        """Bootstrap phase. Returns when status first observes 'streaming'.

        Raises:
          BootstrapTimeout — bootstrap_timeout_sec elapsed without streaming.
          ApiError         — the API returned a 4xx (unrecoverable).
        """
        import time as _time

        deadline = asyncio.get_event_loop().time() + self._cfg.bootstrap_timeout_sec
        # PROVISION milestone (2026-06-01): a much shorter deadline by which the
        # session must reach has_hls / streaming. A healthy session warms up in
        # ~10s; a frozen-then-rotated dead session sits pending/has_hls=false
        # forever. Abandon fast (→ BootstrapTimeout → bootstrap-failure breaker)
        # instead of waiting the full bootstrap_timeout_sec. Once provisioned,
        # we give the FULL timeout for 'streaming' (a provisioning session is
        # healthy; only the never-provisions case is the dead-air risk).
        hls_deadline = asyncio.get_event_loop().time() + self._cfg.hls_provision_deadline_sec
        provisioned = False
        idx = 0
        ticks = 0
        logger.info(
            "poller.bootstrap.start",
            extra={
                "stream_id": self._session.stream_id,
                "timeout_sec": self._cfg.bootstrap_timeout_sec,
                "hls_provision_deadline_sec": self._cfg.hls_provision_deadline_sec,
            },
        )
        while True:
            try:
                status = await self._client.get_session_status(self._session.stream_id)
            except TransientError as e:
                # Treat as a soft "not ready yet" — the supervisor would
                # have to restart the whole session anyway if it's a real
                # network failure. Log and keep polling within the timeout.
                logger.warning(
                    "poller.bootstrap.transient",
                    extra={"stream_id": self._session.stream_id, "error": str(e)},
                )
            else:
                self._session.observe_status(
                    status.status,
                    hls_url=status.hls_url,
                    error_message=status.error_message,
                    end_reason=status.end_reason,
                )
                ticks += 1
                # Per-poll visibility — surfaces what the HeyGen API is actually returning
                # during the wait, even when the status doesn't change. Without
                # this, a 60s "pending" stretch is silent in the logs.
                logger.info(
                    "poller.bootstrap.tick",
                    extra={
                        "stream_id": self._session.stream_id,
                        "tick": ticks,
                        "elapsed_sec": round(_time.monotonic() - self._session.started_at_monotonic, 2),
                        "status": status.status,
                        "has_hls": status.hls_url is not None,
                        "error_message": status.error_message,
                        "end_reason": status.end_reason,
                    },
                )
                if status.status == "streaming" and status.hls_url:
                    return
                if status.status in ("error", "completed"):
                    # The session died before ever streaming. Bubble up so
                    # the supervisor treats this as bootstrap failure.
                    raise BootstrapTimeout(
                        f"Session entered terminal status '{status.status}' during bootstrap "
                        f"(error_message={status.error_message!r}, end_reason={status.end_reason!r})"
                    )
                # PROVISION milestone reached — HLS exists (or already streaming).
                # Stop applying the short provision deadline; the full
                # bootstrap_timeout governs the rest of the wait for 'streaming'.
                if not provisioned and (status.hls_url is not None or status.status == "streaming"):
                    provisioned = True
                    logger.info(
                        "poller.bootstrap.provisioned",
                        extra={
                            "stream_id": self._session.stream_id,
                            "elapsed_sec": round(_time.monotonic() - self._session.started_at_monotonic, 2),
                        },
                    )

            # PROVISION deadline: never reached has_hls within the short window →
            # this session is not coming up. Abandon NOW (fast bootstrap failure)
            # rather than burning the full bootstrap_timeout_sec on dead air.
            if not provisioned and asyncio.get_event_loop().time() >= hls_deadline:
                logger.error(
                    "poller.bootstrap.hls_provision_timeout",
                    extra={
                        "stream_id": self._session.stream_id,
                        "deadline_sec": self._cfg.hls_provision_deadline_sec,
                        "last_status": self._session.last_status,
                    },
                )
                raise BootstrapTimeout(
                    f"Session {self._session.stream_id} did not PROVISION HLS within "
                    f"{self._cfg.hls_provision_deadline_sec}s (status={self._session.last_status}, "
                    f"has_hls=False) — abandoning for a fresh session"
                )

            if asyncio.get_event_loop().time() >= deadline:
                raise BootstrapTimeout(
                    f"Session {self._session.stream_id} did not reach 'streaming' within "
                    f"{self._cfg.bootstrap_timeout_sec}s (last_status={self._session.last_status})"
                )

            interval = _BOOTSTRAP_LADDER[min(idx, len(_BOOTSTRAP_LADDER) - 1)]
            idx += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
                return  # stopped
            except asyncio.TimeoutError:
                pass

    async def run_steady(self) -> None:
        """Steady-state poll. Returns only on stop() or terminal session status."""
        logger.info(
            "poller.steady.start",
            extra={"stream_id": self._session.stream_id, "interval_sec": self._cfg.steady_poll_sec},
        )
        try:
            while not self._stop.is_set():
                if self._session.remote_gone:
                    # An append/finalize already got a 404 "session not found" —
                    # the session is dead on HeyGen even though GET-status may
                    # still say "streaming" (zombie). Return terminal so the
                    # supervisor's wait set completes and recovery opens a fresh
                    # session (instead of the watchdog finalize-looping forever).
                    logger.error(
                        "poller.steady.remote_gone",
                        extra={"stream_id": self._session.stream_id},
                    )
                    return
                try:
                    status = await self._client.get_session_status(self._session.stream_id)
                except TransientError as e:
                    logger.warning(
                        "poller.steady.transient",
                        extra={"stream_id": self._session.stream_id, "error": str(e)},
                    )
                except ApiError as e:
                    # 4xx (e.g. session not found) — terminal.
                    logger.error(
                        "poller.steady.api_error",
                        extra={"stream_id": self._session.stream_id, "code": e.code, "status": e.status_code},
                    )
                    raise
                else:
                    self._session.observe_status(
                        status.status,
                        hls_url=status.hls_url,
                        error_message=status.error_message,
                        end_reason=status.end_reason,
                    )
                    if status.status in ("error", "completed"):
                        logger.info(
                            "poller.steady.terminal",
                            extra={"stream_id": self._session.stream_id, "status": status.status, "end_reason": status.end_reason},
                        )
                        return

                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._cfg.steady_poll_sec)
                    return
                except asyncio.TimeoutError:
                    pass
        finally:
            logger.info("poller.steady.stop", extra={"stream_id": self._session.stream_id})
