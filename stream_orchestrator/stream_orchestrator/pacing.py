"""Producer-side pacing math.

The HeyGen text_stream API returns a `buffered_bytes` counter that monotonically
sums every byte ever posted to a session (heygen/movio/api_service/app/service/
avatar_realtime_text_stream.py:93). It is not a runway gauge. We therefore
maintain runway on our side using the emitter's own speech-rate heuristic so
our estimate matches what the server actually consumes.

See ARCHITECTURE.md §5.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


# Mirror of emitter's _SPEECH_UNITS_PER_SEC at heygen/temporal/activity/
# avatar_realtime_emitter.py:65. 150 units/min → 2.5 units/sec. A unit is
# a whitespace-separated word for Latin scripts; a non-space character for
# CJK-dominant text.
SPEECH_UNITS_PER_SEC = 2.5


# Mirror of emitter's TARGET_CHUNK_DURATION_SEC at
# avatar_realtime_emitter.py:46. The emitter accumulates text in its
# internal batcher until it has at least this many estimated speech-seconds
# before flushing to TTS. Pushing single short sentences leaves the emitter's
# batcher idle waiting for more text; the avatar plays out what it has, hits
# the live edge, and stalls mid-batch — audible as 1-3s mid-word freezes.
#
# Producer-side fix: accumulate sentences on OUR side until estimated speech
# meets/exceeds this target, then push as one delta. The emitter receives a
# full batch in one shot and TTSes it immediately.
#
# Value must mirror the emitter (3.5). A pinning test in tests/test_pacing.py
# guards against drift.
_EMITTER_BATCH_TARGET_SEC = 3.5


# Safety cap on how many sentences accumulate into one batch, even if the
# accumulator hasn't hit _EMITTER_BATCH_TARGET_SEC yet. Bounds the worst
# case if something feeds the batcher empty/sub-character strings forever.
# A real run sees ~3-8 sentences per batch.
_BATCH_MAX_SENTENCES = 50


def _is_no_space_char(ch: str) -> bool:
    """Match the emitter's _is_no_space_char at avatar_realtime_emitter.py:68-80
    exactly — diverging from it would mean our runway estimate drifts from what
    the server actually paces against."""
    cp = ord(ch)
    return (
        (0x4E00 <= cp <= 0x9FFF)
        or (0x3400 <= cp <= 0x4DBF)
        or (0x3040 <= cp <= 0x309F)
        or (0x30A0 <= cp <= 0x30FF)
        or (0xAC00 <= cp <= 0xD7AF)
        or (0x0E00 <= cp <= 0x0E7F)
        or (0x0E80 <= cp <= 0x0EFF)
        or (0x1780 <= cp <= 0x17FF)
    )


def estimate_audio_seconds(text: str) -> float:
    """Estimated speech duration of `text` at SPEECH_UNITS_PER_SEC.

    Latin-dominant text → word count / rate. CJK-dominant text → non-space
    character count / rate. Empty or whitespace-only → 0.0. Mirrors the
    emitter's `_estimate_audio_seconds`.
    """
    stripped = text.strip()
    if not stripped:
        return 0.0
    nonspace = sum(1 for ch in stripped if not ch.isspace())
    if nonspace == 0:
        return 0.0
    no_space_chars = sum(1 for ch in stripped if _is_no_space_char(ch))
    if no_space_chars / nonspace > 0.5:
        units = nonspace
    else:
        units = len(stripped.split())
    return units / SPEECH_UNITS_PER_SEC


class _StateLike(Protocol):
    """Minimum surface runway_sec needs from a Session-state object. Declared
    as a Protocol so the test can stub it without importing the real Session."""

    cumulative_speech_seconds: float
    streaming_observed_at_monotonic: float | None


def runway_sec(state: _StateLike, now_mono: float) -> float:
    """Estimated audio seconds buffered ahead of playback.

    Pre-streaming: returns cumulative speech-seconds pushed (playback hasn't
    started, so nothing has been consumed yet). Post-streaming: subtracts
    wall-elapsed since the first observed `streaming` status.

    `streaming_observed_at_monotonic` is the earliest signal we have that the
    server is consuming audio. Real playback starts slightly later (KVS
    warm-up), so this is biased toward over-feeding, which is safer than the
    alternative — see ARCHITECTURE.md §5.

    The result may be negative when the emitter has out-paced our pushes.
    Callers must not clamp: a negative runway is the only loud signal we have
    that we're starving the session, and the feeder must push hard in response.
    """
    if state.streaming_observed_at_monotonic is None:
        return state.cumulative_speech_seconds
    elapsed = now_mono - state.streaming_observed_at_monotonic
    return state.cumulative_speech_seconds - elapsed


class _CfgLike(Protocol):
    target_low_sec: float
    target_high_sec: float
    warmup_cap_sec: float
    max_silent_sec: float


@dataclass(frozen=True)
class Decision:
    """One pacing tick's output. `sleep_sec` applies to both actions: for
    'push' it's the inter-push gap (small, prevents a tight CPU loop when
    runway is far under); for 'wait' it's the back-off."""

    action: str  # "push" | "wait"
    sleep_sec: float


# Smallest gap between two pushes when we're aggressively topping up runway.
# 50ms keeps the loop responsive without spinning on a hot CPU when the API
# is slow to respond.
_MIN_PUSH_GAP_SEC = 0.05

# Cap on wait_long sleep so a stale state never parks the feeder for minutes.
_MAX_LONG_WAIT_SEC = 5.0


def build_batch(
    next_sentence: "Callable[[], str]",
    *,
    target_sec: float = _EMITTER_BATCH_TARGET_SEC,
    max_sentences: int = _BATCH_MAX_SENTENCES,
) -> str:
    """Pull sentences from `next_sentence()` and concatenate until the
    accumulated estimated speech-time meets or exceeds `target_sec`.

    The feeder wraps `next(SentenceSource)` and passes its bound method here;
    this function does not know about SentenceSource and is pure. Returns the
    joined batch string. Whitespace-only sentences are skipped — they'd be
    no-ops in TTS at best and rejected as empty deltas at worst.

    Why this exists: the HeyGen emitter has its own batcher with the same
    3.5s target (avatar_realtime_emitter.py:46). When the producer pushes
    single short sentences, the emitter's batcher waits for the next sentence
    to fill its window; mid-batch, audio plays out, no new audio is generated,
    and the avatar stalls mid-word for 1-3s. By pushing a full batch in one
    shot, we hand the emitter enough text to flush immediately.

    A single sentence ≥ target_sec returns immediately as a 1-sentence batch.
    Many short sentences accumulate until either the target or max_sentences
    is reached.
    """
    parts: list[str] = []
    accumulated_sec = 0.0
    while accumulated_sec < target_sec and len(parts) < max_sentences:
        sentence = next_sentence()
        if not sentence or not sentence.strip():
            # Defensive: skip empties without counting against max_sentences,
            # so a producer that accidentally enqueues blanks doesn't starve
            # us. Bounded by the outer while-loop's max_sentences anyway.
            continue
        parts.append(sentence)
        accumulated_sec += estimate_audio_seconds(sentence)
    return " ".join(parts)


def decide(runway: float, streaming: bool, cfg: _CfgLike, silent_for_sec: float = 0.0) -> Decision:
    """Decide whether to push more text or wait.

    Pre-streaming (`streaming=False`): push until we've buffered `warmup_cap_sec`
    of speech, then wait. This protects against dumping the whole corpus into
    a cold session that hasn't accepted the HLS handshake yet.

    Post-streaming: push when runway < target_low, wait briefly when in-band,
    wait longer (proportional to overshoot, capped) when above target_high.

    Safety floor (`max_silent_sec`): if we've been silent that long during
    streaming, push regardless of runway. The emitter's 30s idle-timer is
    measured against producer-side silence (not playback runway), so a long
    silence kills the session even with a healthy buffer. See
    PHASE_3_DESIGN.md Bug 2.
    """
    # Safety floor — MUST come first. The runway-band logic exists to keep
    # our queue depth healthy; the floor exists to keep the emitter alive.
    # These are different concerns and a healthy queue doesn't matter if the
    # emitter has already given up. Gated on `streaming` because pre-streaming
    # pacing has its own logic (warmup_cap_sec) — see test cases.
    if streaming and silent_for_sec >= cfg.max_silent_sec:
        return Decision(action="push", sleep_sec=_MIN_PUSH_GAP_SEC)

    if not streaming:
        if runway >= cfg.warmup_cap_sec:
            return Decision(action="wait", sleep_sec=0.5)
        return Decision(action="push", sleep_sec=_MIN_PUSH_GAP_SEC)

    if runway < cfg.target_low_sec:
        return Decision(action="push", sleep_sec=_MIN_PUSH_GAP_SEC)
    if runway > cfg.target_high_sec:
        overshoot = runway - cfg.target_high_sec
        return Decision(action="wait", sleep_sec=min(overshoot, _MAX_LONG_WAIT_SEC))
    # In-band: short hold-off so the runway can drain a bit before re-checking.
    return Decision(action="wait", sleep_sec=0.5)
