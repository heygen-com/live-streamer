"""Per-session state + action surface.

`Session` carries the data the supervisor / feeder / poller need to read, and
the two push methods (`append_text`, `inject_priority_text`) that Module 2
will also call. See ARCHITECTURE.md §4 and §14.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import pacing
from .client import ApiClient, ApiError


logger = logging.getLogger(__name__)


@dataclass
class Session:
    """One Avatar Realtime session — data + the methods that mutate it.

    Field convention: `*_monotonic` fields hold values from `time.monotonic()`,
    used for elapsed-time math (immune to system clock jumps). `*_wall` fields
    hold timezone-aware UTC datetimes, used for log/audit lines.
    """

    stream_id: str
    started_at_monotonic: float
    started_at_wall: datetime
    max_session_time_sec: int

    # Filled in once GET status first returns "streaming".
    streaming_observed_at_monotonic: float | None = None
    hls_url: str | None = None

    # Updated by the poller on every observed status.
    last_status: str = "pending"
    last_status_at_monotonic: float = 0.0
    end_reason: str | None = None
    error_message: str | None = None

    # Set when an append/finalize gets a 404 "session not found" from HeyGen —
    # the session is GONE on the remote even if our GET-status poll still reports
    # "streaming" (a HeyGen zombie state seen live 2026-06-04). The poller checks
    # this and returns terminal so the supervisor's recovery chain opens a fresh
    # session, instead of the watchdog finalize-looping on the dead session.
    remote_gone: bool = False

    # Producer-side bookkeeping (audit + runway math).
    cumulative_speech_seconds: float = 0.0
    bytes_pushed_by_us: int = 0
    last_server_buffered_bytes: int = 0
    append_count: int = 0
    # REAL buffered-audio top (2026-06-03): the max word `end` seen on the
    # /producer/words stream for THIS session — HeyGen's actual TTS'd position,
    # which INCLUDES the [pause] silence + true pace that `cumulative_speech_
    # seconds` (a words/2.5 ESTIMATE) under-counts by ~14%, compounding into an
    # ever-growing buffer. The runway uses max(estimate, this) as the buffer top
    # so the gate sees the REAL backlog and stops over-pushing. Resets to 0 with
    # each new Session (so it's per-session; warmup before any word → estimate).
    latest_word_end_sec: float = 0.0
    # Wall-monotonic time of the most recent word event on /producer/words (any
    # word, not only a new max). Used by the #2 backlog-gate fuse: if no word has
    # arrived for > WORDS_STALE_SEC the words SSE is presumed dead and the runway
    # falls back from the player-backlog B to the wall estimate. 0.0 until the
    # first word (warmup → fuse → estimate). Resets to 0 with each new Session.
    latest_word_end_at_monotonic: float = 0.0

    # Wall-monotonic timestamp of the most recent successful append. Used for
    # telemetry and runway/debug reporting. Initialized in Session.new() to
    # the session start time because the create call seeded the Redis stream
    # server-side at avatar_realtime_v3.py:431.
    last_push_at_monotonic: float = 0.0

    # Set when we POST final:true, so the feeder stops trying.
    finalized: bool = False

    # API client used by the push methods. Excluded from logging by being
    # private (a plain object reference, not part of the dataclass shape we
    # render). field default to satisfy dataclass ordering.
    _client: ApiClient | None = field(default=None, repr=False)
    # Mutex on the API push channel — append_text and inject_priority_text
    # both write to the same HTTP endpoint. Serializing means buffered_bytes
    # in the response is a meaningful ordered snapshot, and there's no
    # ambiguity about which delta produced which counter value.
    _push_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @classmethod
    def new(cls, stream_id: str, max_session_time_sec: int) -> "Session":
        now_mono = time.monotonic()
        return cls(
            stream_id=stream_id,
            started_at_monotonic=now_mono,
            started_at_wall=datetime.now(timezone.utc),
            max_session_time_sec=max_session_time_sec,
            last_status_at_monotonic=now_mono,
            last_push_at_monotonic=now_mono,
        )

    def bind_client(self, client: ApiClient) -> None:
        self._client = client

    # ─── Read-only views ────────────────────────────────────────────────

    def age_sec(self, now_mono: float | None = None) -> float:
        return (now_mono if now_mono is not None else time.monotonic()) - self.started_at_monotonic

    def audio_t0_wall_ms(self) -> int | None:
        """Wall-clock epoch ms when HeyGen's audio-stream position 0 plays.

        word.start (from /v3/avatar-realtime/{stream_id}/words) is measured
        from this t0. Module 2's word_tracker uses this anchor to schedule
        marker fires at the moment audio actually plays, not the moment
        the SSE event arrives (which is up to ~90s ahead of audio).

        Returns None until the session first transitions to `streaming` —
        before that, audio hasn't started playing so t0 isn't defined."""
        if self.streaming_observed_at_monotonic is None:
            return None
        warmup_sec = self.streaming_observed_at_monotonic - self.started_at_monotonic
        return int((self.started_at_wall.timestamp() + warmup_sec) * 1000)

    def runway_sec(self, now_mono: float | None = None) -> float:
        return pacing.runway_sec(self, now_mono if now_mono is not None else time.monotonic())

    def to_health_dict(self) -> dict[str, Any]:
        """Snapshot suitable for /healthz. No secrets, no internals."""
        return {
            "stream_id": self.stream_id,
            "status": self.last_status,
            "age_sec": round(self.age_sec(), 2),
            "runway_sec": round(self.runway_sec(), 2),
            "hls_url_set": self.hls_url is not None,
            "started_at": self.started_at_wall.isoformat(),
            "max_session_time_sec": self.max_session_time_sec,
            "cumulative_speech_seconds": round(self.cumulative_speech_seconds, 2),
            "bytes_pushed_by_us": self.bytes_pushed_by_us,
            "last_server_buffered_bytes": self.last_server_buffered_bytes,
            "append_count": self.append_count,
            "finalized": self.finalized,
            "end_reason": self.end_reason,
        }

    # ─── Status update (called by StatusPoller) ─────────────────────────

    def observe_status(self, status: str, *, hls_url: str | None, error_message: str | None, end_reason: str | None) -> bool:
        """Apply an observed status. Returns True if anything actually changed.

        First transition into `streaming` latches `streaming_observed_at_monotonic`,
        which is the anchor the runway estimator uses for playback start.
        """
        now_mono = time.monotonic()
        changed = (
            status != self.last_status
            or hls_url != self.hls_url
            or end_reason != self.end_reason
            or error_message != self.error_message
        )
        prev_status = self.last_status
        self.last_status = status
        self.last_status_at_monotonic = now_mono

        if status == "streaming" and self.streaming_observed_at_monotonic is None:
            self.streaming_observed_at_monotonic = now_mono
            self.hls_url = hls_url
            logger.info(
                "session.streaming.first_observed",
                extra={
                    "stream_id": self.stream_id,
                    "warmup_sec": round(now_mono - self.started_at_monotonic, 2),
                    "hls_url": hls_url,
                },
            )
        elif status == "streaming" and hls_url and hls_url != self.hls_url:
            # KVS sometimes returns a refreshed signed URL on re-poll — keep
            # the latest so the wrapper page always gets a working URL.
            self.hls_url = hls_url

        if end_reason is not None:
            self.end_reason = end_reason
        if error_message is not None:
            self.error_message = error_message

        if changed and prev_status != status:
            logger.info(
                "session.status.transition",
                extra={"stream_id": self.stream_id, "from": prev_status, "to": status},
            )
        return changed

    # ─── Push methods (the architectural contract Module 2 calls) ───────

    async def append_text(self, delta: str, final: bool = False) -> int:
        """Append a placeholder/normal text delta to the session.

        Returns the server-reported `buffered_bytes` (monotonic cumulative;
        see ARCHITECTURE.md §5 — audit-only, not used for runway).

        Updates our producer-side runway bookkeeping atomically with the
        push so a concurrent runway_sec() read never observes a state where
        the API has seen the delta but our cumulative counter hasn't.
        """
        return await self._push(delta, final=final, priority=False)

    async def inject_priority_text(self, delta: str) -> int:
        """Out-of-band push channel for Module 2 (see ARCHITECTURE.md §14).

        Phase 1: behaves identically to `append_text(delta, final=False)`.
        Module 2 may later wire priority-queue scheduling on this method
        without changing its signature.
        """
        return await self._push(delta, final=False, priority=True)

    async def cancel(self) -> bool:
        """Hard-cancel this HeyGen session.

        Clean shutdown should normally use `append_text("", final=True)` so
        buffered audio can finish. Cancel is a cleanup fallback for the new
        unlimited-idle world: if final cannot be posted, do not leave a
        server-side session alive for hours.
        """
        if self._client is None:
            raise RuntimeError(f"Session {self.stream_id} has no API client bound; call bind_client() first.")
        cancelled = await self._client.cancel_session(self.stream_id)
        self.finalized = True
        return cancelled

    async def _push(self, delta: str, *, final: bool, priority: bool) -> int:
        if self.finalized:
            raise RuntimeError(f"Session {self.stream_id} is already finalized; further pushes are rejected.")
        if not delta and not final:
            raise ValueError("delta must be non-empty unless final=True")
        if self._client is None:
            raise RuntimeError(f"Session {self.stream_id} has no API client bound; call bind_client() first.")

        delta_bytes = len(delta.encode("utf-8"))
        speech_sec = pacing.estimate_audio_seconds(delta)

        async with self._push_lock:
            try:
                buffered_bytes = await self._client.append_text_delta(self.stream_id, delta, final=final)
            except ApiError as e:
                # A 404 here means HeyGen has destroyed the session (it returns
                # "Streaming session not found"). This can happen while GET-status
                # still reports "streaming", so the poller never sees a terminal
                # status and the starvation watchdog finalize-loops on the dead
                # session forever (verified live 2026-06-04: ~2min placeholder
                # freeze, needs a manual M1 restart). Mark the session gone so the
                # poller returns terminal -> supervisor recovery -> fresh session.
                # All append paths (feeder, /producer/push_segment, watchdog
                # finalize) funnel through here, so one catch covers them all.
                if e.status_code == 404:
                    if not self.remote_gone:
                        logger.error(
                            "session.remote_gone",
                            extra={"stream_id": self.stream_id, "code": e.code, "status_code": e.status_code},
                        )
                    self.remote_gone = True
                raise
            self.cumulative_speech_seconds += speech_sec
            self.bytes_pushed_by_us += delta_bytes
            self.last_server_buffered_bytes = buffered_bytes
            self.append_count += 1
            # Refresh append telemetry inside the lock so a concurrent status
            # read cannot observe a server-side delta before local bookkeeping.
            self.last_push_at_monotonic = time.monotonic()
            if final:
                self.finalized = True

        # Audit drift: ours vs server's. Persistent gap = something on the
        # wire is dropping or duplicating. Logged on every push at DEBUG
        # so a full-run audit can grep for `byte_drift!=0`.
        byte_drift = buffered_bytes - self.bytes_pushed_by_us
        logger.info(
            "session.append.ok",
            extra={
                "stream_id": self.stream_id,
                "delta_chars": len(delta),
                "delta_bytes": delta_bytes,
                "speech_sec_estimated": round(speech_sec, 3),
                "runway_sec_after": round(self.runway_sec(), 2),
                "server_buffered_bytes": buffered_bytes,
                "ours_buffered_bytes": self.bytes_pushed_by_us,
                "byte_drift": byte_drift,
                "priority": priority,
                "final": final,
                "append_count": self.append_count,
            },
        )
        return buffered_bytes
