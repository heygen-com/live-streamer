"""Playback-anchor state — the wrapper page tells us how this browser maps
the active HeyGen session's HLS media timeline to wall clock, and we
propagate that sample to Module 2 so word_tracker can schedule marker fires
when the avatar actually speaks the anchor word.

Concept:
  wall_time_at_session_t0 = browser Date.now() - video.currentTime * 1000

The wrapper computes this once per session (and re-anchors every ~10s to
survive stalls / live-edge slips) and POSTs to /control/video_started.
Module 1 stores the most recent anchor per session_id and broadcasts via
/producer/session_clock SSE. Module 2's word_tracker subscribes and uses
the anchor to compute `fire_time = anchor + word.start * 1000` for each
marker.

If word_tracker has no anchor (wrapper not connected yet, brand-new
session before re-anchor lands), it falls back to a constant empirical
delay (`fallback_delay_sec`, default 5s) — better than firing immediately
and producing 5-10s-early swaps. The audio-anchor is the steady-state;
the constant offset is the safety net.

Session rotation invalidates the old anchor. Module 1 stores the latest
anchor per session_id; the wrapper re-POSTs as soon as the new session
starts playing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClockAnchor:
    """One sample of the wrapper's video → wall-clock calibration.

    `wall_time_at_session_t0_ms`: epoch milliseconds (browser's Date.now)
    corresponding to audio-timeline position 0 of `session_id`. Computed
    in-browser as `Date.now() - video.currentTime * 1000` at sample time.

    `wall_time_at_heygen_audio_t0_ms` is retained only as a backwards-
    compatible payload field. It must not be used for primary scheduling:
    supervisor/API status timing is not the same as browser playback timing."""

    session_id: str
    wall_time_at_session_t0_ms: int
    sampled_at_wall_ms: int        # browser's Date.now() at sample
    sample_video_current_time_sec: float
    wall_time_at_heygen_audio_t0_ms: int | None = None

    def to_payload(self) -> dict:
        return {
            "session_id": self.session_id,
            "wall_time_at_session_t0_ms": self.wall_time_at_session_t0_ms,
            "sampled_at_wall_ms": self.sampled_at_wall_ms,
            "sample_video_current_time_sec": self.sample_video_current_time_sec,
            "wall_time_at_heygen_audio_t0_ms": self.wall_time_at_heygen_audio_t0_ms,
        }


class SessionClock:
    """Latest-anchor state + monotonic version counter for SSE broadcast.

    Single-instance per Module 1 daemon, constructed at boot and passed to
    build_app(). POST /control/video_started writes here; the
    /producer/session_clock SSE generator reads here on a poll cycle
    (same pattern as ActivityState and the rest of Module 1's SSE
    generators)."""

    def __init__(self) -> None:
        self._anchor: ClockAnchor | None = None
        self._version: int = 0

    @property
    def anchor(self) -> ClockAnchor | None:
        return self._anchor

    @property
    def version(self) -> int:
        return self._version

    def record(self, anchor: ClockAnchor) -> None:
        """Buffer the latest anchor and bump the version so SSE
        subscribers re-broadcast on their next poll cycle.

        We always accept the most recent sample — re-anchoring under
        stalls or live-edge slips is the whole point. The wrapper
        re-samples every ~10s; word_tracker uses the latest at fire-time."""
        previous = self._anchor
        self._anchor = anchor
        self._version += 1

        # Diagnostic: log the drift between successive anchors for the same
        # session. >100ms between samples means the player isn't advancing
        # at real time (stall or seek). >5s = stall worth investigating.
        anchor_drift_ms: int | None = None
        if previous is not None and previous.session_id == anchor.session_id:
            anchor_drift_ms = anchor.wall_time_at_session_t0_ms - previous.wall_time_at_session_t0_ms

        logger.info(
            "session_clock.anchor_recorded",
            extra={
                "session_id": anchor.session_id,
                "wall_time_at_session_t0_ms": anchor.wall_time_at_session_t0_ms,
                "sample_video_current_time_sec": anchor.sample_video_current_time_sec,
                "anchor_drift_ms_vs_previous": anchor_drift_ms,
                "version": self._version,
            },
        )
