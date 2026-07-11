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

If word_tracker has no anchor yet, it waits for a matching player anchor.
There is deliberately no constant-delay fallback: a cue that cannot be
mapped to video.currentTime is a sync failure, not a successful browser
action.

Session rotation invalidates the old anchor. Module 1 stores the latest
anchor per session_id; the wrapper re-POSTs as soon as the new session
starts playing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass


logger = logging.getLogger(__name__)
_PRIMARY_STALE_MS = 2000
_BACKWARD_JUMP_REJECT_SEC = 2.0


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
    client_id: str = "legacy"
    # Decoded HLS buffer ahead of the playhead, in seconds, as the wrapper's
    # <video> element reports it (buffered.end - currentTime). This is the
    # *real* playback buffer — distinct from the producer's script-runway
    # (cumulative_speech - currentTime), which over-counts text HeyGen has
    # accepted but not yet rendered. None when the wrapper omitted it (older
    # wrapper, or no buffered range yet). The starvation watchdog and the
    # runway gate read this to tell "HeyGen is rendering just-in-time" from
    # "playback has actually stalled."
    buffer_ahead_sec: float | None = None

    def to_payload(self) -> dict:
        return {
            "session_id": self.session_id,
            "wall_time_at_session_t0_ms": self.wall_time_at_session_t0_ms,
            "sampled_at_wall_ms": self.sampled_at_wall_ms,
            "sample_video_current_time_sec": self.sample_video_current_time_sec,
            "wall_time_at_heygen_audio_t0_ms": self.wall_time_at_heygen_audio_t0_ms,
            "client_id": self.client_id,
            "buffer_ahead_sec": self.buffer_ahead_sec,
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
        self._primary_client_id: str | None = None

    @property
    def anchor(self) -> ClockAnchor | None:
        return self._anchor

    @property
    def version(self) -> int:
        return self._version

    @property
    def primary_client_id(self) -> str | None:
        return self._primary_client_id

    def record(self, anchor: ClockAnchor) -> None:
        """Buffer the latest anchor and bump the version so SSE
        subscribers re-broadcast on their next poll cycle.

        We accept the most recent sample from the current primary player.
        Side viewers and media probes can also load wrapper.html, so anchors
        include a browser-generated `client_id`. The first active player for a
        session becomes primary; another player may take over only after the
        primary has gone stale. This keeps a diagnostic tab from rewriting the
        playback clock used by OBS-visible marker timing."""
        previous = self._anchor
        client_id = (anchor.client_id or "legacy").strip() or "legacy"
        if anchor.client_id != client_id:
            anchor = ClockAnchor(
                session_id=anchor.session_id,
                wall_time_at_session_t0_ms=anchor.wall_time_at_session_t0_ms,
                sampled_at_wall_ms=anchor.sampled_at_wall_ms,
                sample_video_current_time_sec=anchor.sample_video_current_time_sec,
                wall_time_at_heygen_audio_t0_ms=anchor.wall_time_at_heygen_audio_t0_ms,
                client_id=client_id,
                buffer_ahead_sec=anchor.buffer_ahead_sec,
            )

        if previous is None or previous.session_id != anchor.session_id:
            self._primary_client_id = client_id
        elif self._primary_client_id is None:
            self._primary_client_id = client_id
        elif client_id != self._primary_client_id:
            primary_stale_ms = anchor.sampled_at_wall_ms - previous.sampled_at_wall_ms
            if primary_stale_ms < _PRIMARY_STALE_MS:
                logger.debug(
                    "session_clock.anchor_ignored_non_primary",
                    extra={
                        "session_id": anchor.session_id,
                        "client_id": client_id,
                        "primary_client_id": self._primary_client_id,
                        "primary_stale_ms": primary_stale_ms,
                    },
                )
                return
            logger.warning(
                "session_clock.primary_client_switched",
                extra={
                    "session_id": anchor.session_id,
                    "from_client_id": self._primary_client_id,
                    "to_client_id": client_id,
                    "primary_stale_ms": primary_stale_ms,
                },
            )
            self._primary_client_id = client_id

        if (
            previous is not None
            and previous.session_id == anchor.session_id
            and previous.client_id == anchor.client_id
            and anchor.sample_video_current_time_sec < previous.sample_video_current_time_sec - _BACKWARD_JUMP_REJECT_SEC
        ):
            logger.error(
                "session_clock.backward_jump_rejected",
                extra={
                    "session_id": anchor.session_id,
                    "client_id": anchor.client_id,
                    "previous_current_time_sec": previous.sample_video_current_time_sec,
                    "incoming_current_time_sec": anchor.sample_video_current_time_sec,
                    "jump_sec": previous.sample_video_current_time_sec - anchor.sample_video_current_time_sec,
                },
            )
            return

        self._anchor = anchor
        self._version += 1

        # Diagnostic: log the drift between successive anchors for the same
        # session. >100ms between samples means the player isn't advancing
        # at real time (stall or seek). >5s = stall worth investigating.
        anchor_drift_ms: int | None = None
        if previous is not None and previous.session_id == anchor.session_id:
            anchor_drift_ms = anchor.wall_time_at_session_t0_ms - previous.wall_time_at_session_t0_ms

        logger.debug(
            "session_clock.anchor_recorded",
            extra={
                "session_id": anchor.session_id,
                "wall_time_at_session_t0_ms": anchor.wall_time_at_session_t0_ms,
                "sample_video_current_time_sec": anchor.sample_video_current_time_sec,
                "anchor_drift_ms_vs_previous": anchor_drift_ms,
                "client_id": anchor.client_id,
                "primary_client_id": self._primary_client_id,
                "version": self._version,
            },
        )
