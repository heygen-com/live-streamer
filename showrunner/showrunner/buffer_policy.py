"""Buffer policy for the browser-host showrunner.

Drafts are disposable. Committed segments are ordered and near-term. HeyGen
runway is already sent to the avatar and cannot be interrupted.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class BufferAction(StrEnum):
    DRAFT_MORE = "draft_more"
    COMMIT_FROM_DRAFT = "commit_from_draft"
    PUSH_TO_HEYGEN = "push_to_heygen"
    WAIT = "wait"


class EventDisposition(StrEnum):
    VOICE_NOW = "voice_now"
    VISUAL_ONLY = "visual_only"
    RECAP_LATER = "recap_later"


@dataclass(frozen=True)
class BufferPolicy:
    draft_low_sec: float = 120.0
    committed_target_sec: float = 24.0
    committed_max_sec: float = 48.0
    # #2 word_end backlog gate (2026-06-04): the runway is now B = the REAL TTS'd
    # backlog (latest_word_end − currentTime), NOT the wall estimate. B does NOT
    # drain during HeyGen render stalls (both word_end and currentTime freeze), so
    # the FLOOR no longer has to absorb ~21s stalls — it only has to cover the
    # push→playable pipeline latency (~10-12s measured) + margin. FLOOR=20,
    # CEILING=35 ⇒ words-ahead bounded ~[20, 20+scene]≈[20,44] (vs 98s-and-growing
    # under the wall estimate). Conservative first pass; validate the live
    # push→playable latency, then tighten. See docs/word-end-backlog-gate-spec.md.
    heygen_push_below_sec: float = 20.0
    heygen_target_high_sec: float = 35.0
    max_voice_eta_normal_sec: float = 24.0
    max_voice_eta_high_sec: float = 36.0
    # Real decoded-video buffer floor. The script-runway (cumulative_speech -
    # currentTime) over-counts text HeyGen has accepted but not yet rendered,
    # so it can read ~50s while the player's actual decoded buffer sits near
    # zero. When the *real* buffer drops to/below this, lean toward feeding
    # even if script-runway reads high — don't sit on a ready scene while the
    # player drains. Flooding is bounded upstream by committed_max_sec and the
    # loop's max_in_flight cap, so a low value here is safe. None real-buffer
    # readings (older wrapper / pre-buffered-range) leave the gate on the
    # script-runway path unchanged. A true playback stall (buffer~0 AND
    # currentTime frozen) is the starvation watchdog's job, not the gate's —
    # pushing more text can't fill a video buffer HeyGen has stopped rendering.
    #
    # 2026-06-01: raised 5.0 → 10.0 after the 23:14 freeze. HeyGen pauses its
    # CURL read of our text stream when we stop appending, drains decoded audio,
    # then 404-storms its tts_stream and auto-eofrs. A 5s floor left almost no
    # margin between "real buffer noticed low" and "buffer empty + frozen"; 10s
    # gives the push→TTS→decode round-trip (~9-12s emitter latency) time to
    # refill before the player runs dry.
    real_buffer_floor_sec: float = 10.0


@dataclass(frozen=True)
class BufferSnapshot:
    draft_backlog_sec: float
    committed_queue_sec: float
    heygen_runway_sec: float
    # Real decoded-video buffer ahead of the playhead, seconds, as reported by
    # the wrapper's <video> element. None when unavailable (older wrapper, no
    # buffered range yet, or player clock not ready). Distinct from
    # heygen_runway_sec, which is the script-runway estimate.
    real_buffer_sec: float | None = None

    @property
    def speak_eta_for_new_commit_sec(self) -> float:
        return max(0.0, self.heygen_runway_sec) + max(0.0, self.committed_queue_sec)

    def real_buffer_below(self, floor_sec: float) -> bool:
        """True only when the real decoded buffer is *known* and at/below the
        floor. A None reading is never "low" — we fall back to the script-runway
        gate rather than guessing, so an older wrapper or a not-yet-buffered
        player doesn't trigger spurious pushes."""
        return self.real_buffer_sec is not None and self.real_buffer_sec <= floor_sec


@dataclass(frozen=True)
class BufferDecision:
    actions: tuple[BufferAction, ...]
    reasons: tuple[str, ...]


def decide_buffer_actions(snapshot: BufferSnapshot, policy: BufferPolicy = BufferPolicy()) -> BufferDecision:
    actions: list[BufferAction] = []
    reasons: list[str] = []

    if snapshot.draft_backlog_sec < policy.draft_low_sec:
        actions.append(BufferAction.DRAFT_MORE)
        reasons.append("draft backlog below target")

    if snapshot.committed_queue_sec < policy.committed_target_sec:
        actions.append(BufferAction.COMMIT_FROM_DRAFT)
        reasons.append("committed queue below target")
    elif snapshot.committed_queue_sec >= policy.committed_max_sec:
        reasons.append("committed queue at hard cap")

    # NOTE: advisory/INFORMATIONAL only — serialized into RuntimeStatus for
    # /debug. The live push gate is autonomous_loop._wait_until_runway_low +
    # runtime.push_next_if_needed.
    #
    # 2026-06-02: the real-buffer override was REMOVED from the push decision
    # entirely. HeyGen decodes just-ahead of playback, so the decoded buffer is
    # structurally a few seconds and `real_buffer_low` was ~always true — it was
    # not a real signal and it drove the runway overshoot (gate kept feeding to
    # ~94s). Push cadence is now pure runway control: low-water `heygen_push_below_sec`
    # AND a high-water cap at `heygen_target_high_sec` (never push at/above the
    # cap — the missing high-water stop that let the buffer balloon).
    if (
        snapshot.committed_queue_sec > 0
        and snapshot.heygen_runway_sec <= policy.heygen_push_below_sec
        and snapshot.heygen_runway_sec < policy.heygen_target_high_sec
    ):
        actions.append(BufferAction.PUSH_TO_HEYGEN)
        reasons.append("heygen runway below push threshold")
    elif snapshot.heygen_runway_sec >= policy.heygen_target_high_sec:
        reasons.append("heygen runway at/above high-water cap")

    if not actions:
        actions.append(BufferAction.WAIT)
        reasons.append("buffers within target bands")

    return BufferDecision(actions=tuple(actions), reasons=tuple(reasons))


def event_disposition(
    snapshot: BufferSnapshot,
    *,
    priority: str = "normal",
    policy: BufferPolicy = BufferPolicy(),
) -> tuple[EventDisposition, float]:
    eta = snapshot.speak_eta_for_new_commit_sec
    max_eta = policy.max_voice_eta_high_sec if priority == "high" else policy.max_voice_eta_normal_sec
    if eta <= max_eta and snapshot.committed_queue_sec < policy.committed_max_sec:
        return EventDisposition.VOICE_NOW, eta
    if priority == "high":
        return EventDisposition.RECAP_LATER, eta
    return EventDisposition.VISUAL_ONLY, eta
