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
import time
from dataclasses import dataclass
from typing import Any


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


# ─── Direct-producer runway snapshot ────────────────────────────────────────
# Moved here 2026-06-07 from http_server so the HTTP layer (/healthz,
# /debug/state, /producer/push_segment) AND the supervisor audit log all report
# the SAME runway number. Before this, /healthz + supervisor.audit showed the
# legacy wall-clock pacing estimate (Session.runway_sec — over-counts on long
# sessions) while the push gate used the real player_backlog below, so the two
# disagreed (gate ~19s vs /healthz ~80s) — confusing. Single source of truth now.
# This module is the right home: it owns the player clock anchor the calc reads,
# and both http_server and supervisor already depend on it (never the reverse).

_PLAYER_CLOCK_READY_MAX_AGE_MS = 2_000

# #2 word_end backlog gate (2026-06-04). The runway producers trust is
# B = latest_word_end − currentTime (real TTS'd-audio backlog, media-time). The
# fuse falls back to the wall estimate only when the words SSE is GENUINELY dead.
# Calibrated 2026-06-04 (8.0 → 25.0): HeyGen emits word events in BURSTS with gaps
# up to ~16s in normal operation (measured: 27 gaps of 11-16s in one run), so 8s
# tripped the fuse ~86% of the time and ran the gate on the (often-negative) wall
# estimate instead of B. B self-handles a word-burst gap on its own — with
# word_end momentarily frozen, B = word_end − advancing currentTime just drains
# and recovers on the next burst — so the fuse must only fire on a real outage
# (no words for >25s, well past HeyGen's burst cadence). See the spec.
_WORDS_STALE_SEC = 25.0
# When the fuse is engaged, the runway (word_end − currentTime, or the wall
# estimate during warmup) is clamped to this — bounding a drifted/absurd value
# during an SSE outage so it can't re-open the unbounded over-push.
#
# MUST stay AT/ABOVE the showrunner's heygen_target_high_sec (the high-water
# "stop pushing" cap, 55s). At 35 it sat INSIDE the gate's dead zone
# [heygen_push_below_sec=20, heygen_target_high_sec=55]: a words-stale event on a
# genuinely-deep buffer (e.g. 142s) clamped the reported runway to 35 — too high
# to push (needs ≤20), too low to trip the cap (needs ≥55) — so the gate just
# waited out its 90s timeout and the producer stalled. Verified live 2026-06-05
# (session 0e83dfa3): ~1h healthy stream, then a words-stale fuse pinned runway at
# exactly 35.0 → runway_gate_timeout → appends froze → 73-min stale stream.
# 60 > 55 so a genuinely-deep buffer now trips the high-water cap (hold, don't
# over-feed) instead of dead-zoning; the frozen-clock / true-starve cases are
# unchanged (they still escape via the gate's max-wait timeout, exactly as at 35).
_FUSE_CLAMP_SEC = 60.0


def direct_runway_snapshot(
    session: Any, session_clock: "SessionClock", *, now_wall_ms: int | None = None
) -> dict[str, Any]:
    """Return the runway value direct producers should trust.

    The historical producer estimate subtracts wall time from first
    status=streaming. That is good enough for placeholder pacing, but it lies
    during HLS stalls because wall time keeps moving while OBS's video element
    is frozen. For showrunner/browser sync, prefer the wrapper player's latest
    sampled currentTime.
    """
    if now_wall_ms is None:
        now_wall_ms = int(time.time() * 1000)

    estimated = float(session.runway_sec())
    anchor = session_clock.anchor
    base: dict[str, Any] = {
        "runway_sec": round(estimated, 2),
        "runway_clock_source": "producer_estimate",
        "producer_estimated_runway_sec": round(estimated, 2),
        "player_clock_ready": False,
        "player_clock_reason": "missing",
        "player_clock_age_ms": None,
        "player_clock_current_time_sec": None,
        "player_clock_client_id": None,
        "player_clock_primary_client_id": session_clock.primary_client_id,
        "player_buffer_ahead_sec": None,
    }
    if anchor is None:
        return base
    if anchor.session_id != session.stream_id:
        return {
            **base,
            "player_clock_reason": "session_mismatch",
            "player_clock_client_id": anchor.client_id,
        }

    age_ms = now_wall_ms - anchor.sampled_at_wall_ms
    base.update(
        {
            "player_clock_age_ms": age_ms,
            "player_clock_current_time_sec": round(anchor.sample_video_current_time_sec, 3),
            "player_clock_client_id": anchor.client_id,
            "player_buffer_ahead_sec": (
                round(float(anchor.buffer_ahead_sec), 3)
                if isinstance(anchor.buffer_ahead_sec, (int, float))
                else None
            ),
        }
    )
    if age_ms < -1_000 or age_ms > _PLAYER_CLOCK_READY_MAX_AGE_MS:
        return {**base, "player_clock_reason": "stale"}

    cumulative = getattr(session, "cumulative_speech_seconds", None)
    if not isinstance(cumulative, (int, float)):
        return {**base, "player_clock_reason": "missing_cumulative_speech_seconds"}

    # 2026-06-04 — #2 word_end backlog gate. runway_sec = B, the REAL TTS'd-audio
    # backlog ahead of the player:  B = latest_word_end − currentTime. Both terms
    # are MEDIA-TIME, so B is immune to wall-clock stall-drift and is accurate to
    # this voice's true pace + [pause] silence (no words/2.2 estimate error). B
    # stays high through HeyGen render hiccups (currentTime freezes but word_end
    # is already far ahead → hold) and only drains on a genuine text-starve
    # (word_end frozen, currentTime catches up → push). Verified vs timeline.jsonl;
    # see docs/word-end-backlog-gate-spec.md §3.
    #
    # FUSE: if the words SSE goes stale (no word for > _WORDS_STALE_SEC) or none
    # has arrived yet (warmup), word_end is frozen and B would lie — fall back to
    # the wall estimate, CLAMPED to _FUSE_CLAMP_SEC so a drifted estimate during an
    # outage can't re-open the unbounded over-push. (Hysteresis on the fuse is a
    # deferred refinement — the clamp makes a fresh/stale flap benign, since both
    # signals then sit in the same bounded range. Add it if a live soak shows
    # fuse flap on a jittery SSE.)
    word_end = float(getattr(session, "latest_word_end_sec", 0.0) or 0.0)
    word_at = float(getattr(session, "latest_word_end_at_monotonic", 0.0) or 0.0)
    words_age = (time.monotonic() - word_at) if word_at > 0 else float("inf")
    if word_end <= 0 or words_age > _WORDS_STALE_SEC:
        # The word stream is stale, so word_end is FROZEN below the real generated
        # position: we keep pushing text and HeyGen keeps generating audio past
        # word_end, but no word events arrive to advance it. word_end - currentTime
        # then drains to 0 as the player passes the frozen point, and the gate
        # OVER-PUSHES. Verified 2026-06-07: session 4747a5b2 ballooned to ~900s of
        # backend backlog this way during a words-SSE drop (the runway read 0.0 via
        # this fuse while the real backlog was ~900s), monopolizing the GPU worker
        # and starving the next sessions. Fix: use the two signals that STAY FRESH
        # during a word-SSE drop -- cumulative_speech_seconds (our own push counter)
        # and currentTime (player anchor, a separate channel from the word stream).
        # Take the larger generated-position estimate minus currentTime, clamped, so
        # a stalled player reports its true (large) backlog and the gate HOLDS.
        if word_end > 0:
            generated = max(word_end, float(cumulative))
            fused = max(0.0, min(generated - float(anchor.sample_video_current_time_sec), _FUSE_CLAMP_SEC))
        else:
            fused = max(0.0, min(float(estimated), _FUSE_CLAMP_SEC))  # true warmup: no words yet

        return {
            **base,
            "runway_sec": round(fused, 2),
            "runway_clock_source": "producer_estimate_fuse",
            "buffered_word_end_sec": round(word_end, 2) if word_end > 0 else None,
            "player_clock_ready": True,
            "player_clock_reason": "words_stale" if word_end > 0 else "warmup",
        }
    backlog = max(0.0, word_end - float(anchor.sample_video_current_time_sec))
    return {
        **base,
        "runway_sec": round(backlog, 2),
        "runway_clock_source": "player_backlog",
        "buffered_word_end_sec": round(word_end, 2),
        "player_clock_ready": True,
        "player_clock_reason": "ok",
    }
