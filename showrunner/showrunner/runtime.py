"""Minimal showrunner runtime coordinator."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .buffer_policy import (
    BufferDecision,
    BufferPolicy,
    BufferSnapshot,
    EventDisposition,
    decide_buffer_actions,
    event_disposition,
)
from .commit_queue import CommitQueue, PlannedSegment
from .producer_client import ProducerAppendResult
from .segment_plan import SegmentPlan, SegmentPlanError, compile_segment


class ProducerLike(Protocol):
    async def runway(self) -> dict[str, Any]: ...

    async def append_segment(self, segment, *, max_runway_sec: float = 55.0) -> ProducerAppendResult: ...


@dataclass(frozen=True)
class PushResult:
    pushed: bool
    reason: str
    segment_id: str | None = None
    runway_sec: float | None = None


@dataclass(frozen=True)
class RuntimeStatus:
    """Current pacing state for the showrunner loop.

    This is the control-plane answer to "can I safely speak something new
    soon?" It keeps chat/events from blindly entering a stale speech buffer.
    """

    snapshot: BufferSnapshot
    decision: BufferDecision
    event_disposition: EventDisposition
    event_speak_eta_sec: float
    producer_payload: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "draft_backlog_sec": self.snapshot.draft_backlog_sec,
            "committed_queue_sec": self.snapshot.committed_queue_sec,
            "heygen_runway_sec": self.snapshot.heygen_runway_sec,
            "speak_eta_for_new_commit_sec": self.snapshot.speak_eta_for_new_commit_sec,
            "event_disposition": self.event_disposition.value,
            "event_speak_eta_sec": self.event_speak_eta_sec,
            "actions": [action.value for action in self.decision.actions],
            "reasons": list(self.decision.reasons),
            "producer": self.producer_payload,
        }


class ShowrunnerRuntime:
    """Coordinates the first safe loop: plan -> commit -> push when runway is low."""

    def __init__(
        self,
        *,
        queue: CommitQueue,
        producer: ProducerLike,
        policy: BufferPolicy = BufferPolicy(),
        on_segment_pushed: Callable[[PlannedSegment], Awaitable[None]] | None = None,
    ):
        self._queue = queue
        self._producer = producer
        self._policy = policy
        self._on_segment_pushed = on_segment_pushed

    def accept_plan(self, plan: SegmentPlan, *, segment_id: str | None = None):
        resolved_segment_id = segment_id or ""
        try:
            compiled = compile_segment(plan)
        except SegmentPlanError as e:
            from .commit_queue import CommitResult

            return CommitResult(
                accepted=False,
                segment_id=resolved_segment_id,
                reason=str(e),
            )
        planned = self._queue.plan(compiled, segment_id=segment_id)
        return self._queue.commit(planned)

    async def status(self, *, draft_backlog_sec: float = 0.0, event_priority: str = "normal") -> RuntimeStatus:
        runway = await self._producer.runway()
        runway_sec = float(runway.get("runway_sec", 0.0))
        snapshot = BufferSnapshot(
            draft_backlog_sec=draft_backlog_sec,
            committed_queue_sec=self._queue.committed_speech_sec,
            heygen_runway_sec=runway_sec,
        )
        disposition, eta = event_disposition(snapshot, priority=event_priority, policy=self._policy)
        return RuntimeStatus(
            snapshot=snapshot,
            decision=decide_buffer_actions(snapshot, policy=self._policy),
            event_disposition=disposition,
            event_speak_eta_sec=eta,
            producer_payload=runway,
        )

    async def push_next_if_needed(self) -> PushResult:
        runway = await self._producer.runway()
        runway_sec = float(runway.get("runway_sec", 0.0))
        session_id = runway.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return PushResult(pushed=False, reason="producer session not ready", runway_sec=runway_sec)
        if runway.get("player_clock_ready") is False:
            return PushResult(pushed=False, reason="player clock not ready", runway_sec=runway_sec)
        if runway_sec > self._policy.heygen_push_below_sec:
            return PushResult(pushed=False, reason="heygen runway above push threshold", runway_sec=runway_sec)

        next_segment = self._queue.peek_next_for_speech()
        if next_segment is None:
            return PushResult(pushed=False, reason="no committed segment ready", runway_sec=runway_sec)

        append_result = await self._producer.append_segment(
            next_segment,
            max_runway_sec=self._policy.heygen_push_below_sec,
        )
        if not append_result.accepted:
            return PushResult(
                pushed=False,
                reason=append_result.reason or "producer did not accept segment",
                runway_sec=append_result.runway_sec,
            )
        spoken = self._queue.pop_for_speech()
        if spoken is not None and self._on_segment_pushed is not None:
            await self._on_segment_pushed(spoken)
        return PushResult(
            pushed=True,
            reason="pushed committed segment to producer",
            segment_id=spoken.segment_id if spoken is not None else next_segment.segment_id,
            runway_sec=runway_sec,
        )
