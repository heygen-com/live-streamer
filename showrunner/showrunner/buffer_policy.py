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
    committed_target_sec: float = 45.0
    committed_max_sec: float = 90.0
    heygen_push_below_sec: float = 20.0
    heygen_target_high_sec: float = 50.0
    producer_silence_force_push_sec: float = 25.0
    max_voice_eta_normal_sec: float = 60.0
    max_voice_eta_high_sec: float = 90.0


@dataclass(frozen=True)
class BufferSnapshot:
    draft_backlog_sec: float
    committed_queue_sec: float
    heygen_runway_sec: float

    @property
    def speak_eta_for_new_commit_sec(self) -> float:
        return max(0.0, self.heygen_runway_sec) + max(0.0, self.committed_queue_sec)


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

    if snapshot.heygen_runway_sec <= policy.heygen_push_below_sec and snapshot.committed_queue_sec > 0:
        actions.append(BufferAction.PUSH_TO_HEYGEN)
        reasons.append("heygen runway below push threshold")
    elif snapshot.heygen_runway_sec > policy.heygen_target_high_sec:
        reasons.append("heygen runway above target")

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
