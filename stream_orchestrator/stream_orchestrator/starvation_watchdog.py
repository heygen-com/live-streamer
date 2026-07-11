"""Starvation watchdog — recover a HeyGen session whose playback has stalled.

Root cause this addresses (live 2026-06-01 freeze): HeyGen's TTS pipeline
stopped producing audio (S3 404 storm) while our `/text` cadence stayed
healthy. The wrapper's `<video>` froze at a fixed `currentTime` with the
decoded buffer riding ~0, and nothing recovered it — ~160s of dead air until
the operator killed the run. The runway gate cannot fix this: pushing more
text can't fill a video buffer HeyGen has stopped rendering. Only rotating to a
fresh session can.

We detect the stall from the player anchor the wrapper already POSTs every
~250ms (now carrying `buffer_ahead_sec`): the real decoded buffer is at/below a
floor AND the video `currentTime` has not advanced for longer than a grace
window, while *fresh* anchors keep arriving (so the wrapper is alive — a dead
wrapper is a different failure the player-clock staleness path already covers).

On trigger we finalize the current session (`append_text("", final=True)`) —
the exact hook `POST /debug/rotate_session` uses — and the supervisor's existing
recovery path raises `SessionDeath`, rotates to a new session, and clears the
producer queue via the `on_recovery` callback. The watchdog never raises into
the supervisor's death-detection wait set; it acts, logs, and keeps polling.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from .session_clock import ClockAnchor, SessionClock

logger = logging.getLogger(__name__)

# Decoded buffer at/below this (seconds) counts as "empty" for stall detection.
# A true starvation freeze rides ~0; the healthy live edge also dips briefly,
# which is why the advancing-currentTime test below is the real discriminator —
# this floor only distinguishes a starved freeze from a deliberate paused player
# that still has buffer.
_DEFAULT_BUFFER_FLOOR_SEC = 0.75
# currentTime frozen this long (seconds) while the buffer is empty → recover.
# Long enough to ride out an ordinary HLS hiccup (live data showed stalls up to
# ~21s, but those self-recovered with buffer present); short enough that a true
# TTS-starvation freeze doesn't sit as dead air for minutes.
_DEFAULT_FREEZE_GRACE_SEC = 12.0
# currentTime must advance by more than this (seconds) between anchors to count
# as "playing". Guards float jitter on a frozen clock.
_CURRENT_TIME_EPSILON_SEC = 0.05
# Ignore anchors older than this (ms): a stale anchor means the wrapper stopped
# POSTing (wrapper death), not TTS starvation — different failure, different fix.
_ANCHOR_MAX_AGE_MS = 4000
_DEFAULT_CHECK_INTERVAL_SEC = 1.0


@dataclass
class _WatchdogState:
    """Per-session freeze-tracking state. Reset on session change / recovery."""

    session_id: str | None = None
    last_current_time_sec: float | None = None
    frozen_since_monotonic: float | None = None


@dataclass(frozen=True)
class StarvationDecision:
    recover: bool
    reason: str
    frozen_for_sec: float | None = None


def _coerce_buffer(value: Any) -> float | None:
    if isinstance(value, bool):  # bool is an int subclass — reject explicitly
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


class StarvationWatchdog:
    """Polls the player anchor; finalizes a starved session to force rotation.

    `evaluate` is the pure decision core (state lives on the instance, mutated
    in place) and is unit-tested directly. `run` is the thin async poll loop.
    `monotonic`/`wall_ms` are injectable so tests drive time deterministically.
    """

    def __init__(
        self,
        *,
        supervisor: Any,
        session_clock: SessionClock,
        stop_event: asyncio.Event,
        on_recover: Callable[[StarvationDecision], None] | None = None,
        buffer_floor_sec: float = _DEFAULT_BUFFER_FLOOR_SEC,
        freeze_grace_sec: float = _DEFAULT_FREEZE_GRACE_SEC,
        check_interval_sec: float = _DEFAULT_CHECK_INTERVAL_SEC,
        current_time_epsilon_sec: float = _CURRENT_TIME_EPSILON_SEC,
        anchor_max_age_ms: int = _ANCHOR_MAX_AGE_MS,
        monotonic: Callable[[], float] = time.monotonic,
        wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self._supervisor = supervisor
        self._session_clock = session_clock
        self._stop = stop_event
        self._on_recover = on_recover
        self._buffer_floor_sec = buffer_floor_sec
        self._freeze_grace_sec = freeze_grace_sec
        self._check_interval_sec = check_interval_sec
        self._epsilon = current_time_epsilon_sec
        self._anchor_max_age_ms = anchor_max_age_ms
        self._monotonic = monotonic
        self._wall_ms = wall_ms
        self._state = _WatchdogState()

    @classmethod
    def from_env(cls, **kwargs: Any) -> "StarvationWatchdog":
        """Construct with optional env overrides for the operational knobs.

        STREAM_ORCHESTRATOR_STARVATION_GRACE_SEC,
        STREAM_ORCHESTRATOR_STARVATION_BUFFER_FLOOR_SEC,
        STREAM_ORCHESTRATOR_STARVATION_CHECK_INTERVAL_SEC."""

        def _f(env: str, default: float) -> float:
            raw = os.environ.get(env)
            if raw is None:
                return default
            try:
                return float(raw)
            except ValueError:
                logger.warning("starvation_watchdog.bad_env value=%s env=%s", raw, env)
                return default

        return cls(
            buffer_floor_sec=_f("STREAM_ORCHESTRATOR_STARVATION_BUFFER_FLOOR_SEC", _DEFAULT_BUFFER_FLOOR_SEC),
            freeze_grace_sec=_f("STREAM_ORCHESTRATOR_STARVATION_GRACE_SEC", _DEFAULT_FREEZE_GRACE_SEC),
            check_interval_sec=_f("STREAM_ORCHESTRATOR_STARVATION_CHECK_INTERVAL_SEC", _DEFAULT_CHECK_INTERVAL_SEC),
            **kwargs,
        )

    def evaluate(
        self,
        anchor: ClockAnchor | None,
        streaming_session_id: str | None,
        *,
        now_monotonic: float,
        now_wall_ms: int,
    ) -> StarvationDecision:
        st = self._state

        # No streaming session, no anchor, or anchor for a different session →
        # nothing to judge. Drop any in-progress freeze timer.
        if streaming_session_id is None or anchor is None or anchor.session_id != streaming_session_id:
            st.frozen_since_monotonic = None
            st.last_current_time_sec = None
            st.session_id = streaming_session_id
            return StarvationDecision(False, "no streaming anchor")

        # Stale anchor → the wrapper stopped POSTing. That's wrapper death, not
        # TTS starvation; let the player-clock staleness path own it.
        age_ms = now_wall_ms - anchor.sampled_at_wall_ms
        if age_ms > self._anchor_max_age_ms or age_ms < -1_000:
            st.frozen_since_monotonic = None
            return StarvationDecision(False, "anchor stale")

        # First fresh anchor for this session — establish a baseline. Detecting
        # a freeze needs at least one prior sample to compare against.
        if st.session_id != anchor.session_id:
            st.session_id = anchor.session_id
            st.last_current_time_sec = anchor.sample_video_current_time_sec
            st.frozen_since_monotonic = None
            return StarvationDecision(False, "new session baseline")

        ct = anchor.sample_video_current_time_sec
        prev = st.last_current_time_sec
        advancing = prev is None or (ct - prev) > self._epsilon
        if advancing:
            st.last_current_time_sec = ct
            st.frozen_since_monotonic = None
            return StarvationDecision(False, "currentTime advancing")

        # currentTime is not advancing. Is the decoded buffer empty?
        buf = _coerce_buffer(anchor.buffer_ahead_sec)
        buffer_low = buf is not None and buf <= self._buffer_floor_sec
        if not buffer_low:
            # Frozen but buffer present (or unknown) → a paused/seeking player,
            # not TTS starvation. Rotating wouldn't help; don't arm the timer.
            st.frozen_since_monotonic = None
            return StarvationDecision(False, "currentTime frozen but buffer present")

        if st.frozen_since_monotonic is None:
            st.frozen_since_monotonic = now_monotonic
            return StarvationDecision(False, "freeze detected, grace started", frozen_for_sec=0.0)

        frozen_for = now_monotonic - st.frozen_since_monotonic
        if frozen_for >= self._freeze_grace_sec:
            # Disarm so we don't re-fire every tick before rotation lands; the
            # new session resets the baseline and re-arms cleanly.
            st.frozen_since_monotonic = None
            return StarvationDecision(
                True,
                "starvation: decoded buffer empty and currentTime frozen past grace",
                frozen_for_sec=frozen_for,
            )
        return StarvationDecision(False, "freezing", frozen_for_sec=frozen_for)

    async def run(self) -> None:
        """Poll until the stop event is set. Never raises into the caller."""
        logger.info(
            "starvation_watchdog.started buffer_floor_sec=%.2f freeze_grace_sec=%.1f check_interval_sec=%.1f",
            self._buffer_floor_sec,
            self._freeze_grace_sec,
            self._check_interval_sec,
        )
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._check_interval_sec)
                return  # stop signalled
            except asyncio.TimeoutError:
                pass
            try:
                await self._tick()
            except Exception:  # noqa: BLE001 — a watchdog must never die
                logger.exception("starvation_watchdog.tick_failed")

    async def _tick(self) -> None:
        session = self._supervisor.current_session
        streaming_id = (
            session.stream_id
            if (session is not None and getattr(session, "last_status", None) == "streaming")
            else None
        )
        decision = self.evaluate(
            self._session_clock.anchor,
            streaming_id,
            now_monotonic=self._monotonic(),
            now_wall_ms=self._wall_ms(),
        )
        if not decision.recover:
            return

        logger.error(
            "starvation_watchdog.recovery_triggered",
            extra={
                "stream_id": streaming_id,
                "frozen_for_sec": round(decision.frozen_for_sec, 2) if decision.frozen_for_sec is not None else None,
                "reason": decision.reason,
            },
        )
        if session is not None:
            try:
                # final=True finalizes the session at HeyGen; the supervisor's
                # watcher detects the finalized state and raises SessionDeath,
                # triggering the existing recovery → new-session chain. Same hook
                # as POST /debug/rotate_session.
                await session.append_text("", final=True)
            except Exception as e:  # noqa: BLE001 — best-effort; never crash the watchdog
                logger.warning("starvation_watchdog.finalize_failed", extra={"error": str(e)})
        if self._on_recover is not None:
            try:
                self._on_recover(decision)
            except Exception:  # noqa: BLE001
                logger.exception("starvation_watchdog.on_recover_failed")
