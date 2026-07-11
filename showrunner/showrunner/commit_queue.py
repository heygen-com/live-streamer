"""Small committed-segment queue with an explicit commit gate."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4

from .buffer_policy import BufferPolicy
from .event_log import EventLog
from .events import EventType, StreamEvent
from .segment_plan import CompiledSegment


@dataclass(frozen=True)
class PlannedSegment:
    compiled: CompiledSegment
    segment_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class CommitResult:
    accepted: bool
    segment_id: str
    reason: str


class CommitQueue:
    """The boundary between disposable plans and speech commitments."""

    def __init__(self, *, event_log: EventLog | None = None, policy: BufferPolicy = BufferPolicy()):
        self._event_log = event_log
        self._policy = policy
        self._items: list[PlannedSegment] = []

    @property
    def committed_speech_sec(self) -> float:
        return round(sum(item.compiled.estimated_speech_sec for item in self._items), 2)

    @property
    def size(self) -> int:
        return len(self._items)

    def peek_next_for_speech(self) -> PlannedSegment | None:
        return self._items[0] if self._items else None

    def plan(self, compiled: CompiledSegment, *, segment_id: str | None = None) -> PlannedSegment:
        planned = PlannedSegment(compiled=compiled, segment_id=segment_id or uuid4().hex)
        self._append(
            StreamEvent(
                type=EventType.SEGMENT_PLANNED,
                segment_id=planned.segment_id,
                payload=_segment_payload(compiled),
            )
        )
        return planned

    def commit(self, planned: PlannedSegment) -> CommitResult:
        next_total = self.committed_speech_sec + planned.compiled.estimated_speech_sec
        if next_total > self._policy.committed_max_sec:
            return CommitResult(
                accepted=False,
                segment_id=planned.segment_id,
                reason="committed queue hard cap would be exceeded",
            )

        self._items.append(planned)
        self._append(
            StreamEvent(
                type=EventType.SEGMENT_COMMITTED,
                segment_id=planned.segment_id,
                payload={
                    **_segment_payload(planned.compiled),
                    "committed_queue_sec": self.committed_speech_sec,
                },
            )
        )
        return CommitResult(accepted=True, segment_id=planned.segment_id, reason="committed")

    def pop_for_speech(self) -> PlannedSegment | None:
        if not self._items:
            return None
        planned = self._items.pop(0)
        self._append(
            StreamEvent(
                type=EventType.SEGMENT_SPEAKING,
                segment_id=planned.segment_id,
                payload={
                    **_segment_payload(planned.compiled),
                    "committed_queue_sec": self.committed_speech_sec,
                },
            )
        )
        return planned

    def discard(self, segment_id: str) -> int:
        """Remove committed segment(s) by id without speaking them.

        Used when a queued scene is invalidated before it can be pushed
        (e.g., the live page diverged from what the scene was authored
        against). Returns the number of segments removed. Logs each as
        ABANDONED so the trace shows the scene was dropped, not spoken.
        """
        kept: list[PlannedSegment] = []
        removed = 0
        for item in self._items:
            if item.segment_id == segment_id:
                removed += 1
                self._append(
                    StreamEvent(
                        type=EventType.SEGMENT_ABANDONED,
                        segment_id=item.segment_id,
                        payload={"reason": "discarded_before_push"},
                    )
                )
            else:
                kept.append(item)
        self._items = kept
        return removed

    def _append(self, event: StreamEvent) -> None:
        if self._event_log is not None:
            self._event_log.append(event)


def _segment_payload(compiled: CompiledSegment) -> dict:
    return {
        "title": compiled.title,
        "spoken_text": compiled.spoken_text,
        "word_tracking_text": compiled.word_tracking_text,
        "estimated_speech_sec": compiled.estimated_speech_sec,
        "markers": [marker.to_json_record() for marker in compiled.markers],
        "source": compiled.source,
    }
