from pathlib import Path

import pytest

from showrunner.buffer_policy import BufferPolicy
from showrunner.commit_queue import CommitQueue
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.segment_plan import compile_segment, parse_segment_plan


@pytest.fixture
def event_log(tmp_path: Path):
    log = EventLog(tmp_path / "events.db")
    log.open()
    try:
        yield log
    finally:
        log.close()


def _compiled_segment():
    plan = parse_segment_plan(
        """
        {
          "title": "Pricing scan",
          "narration": "I am opening the pricing page now. Watch the limits column.",
          "cues": [
            {"anchor": "pricing page", "op": "click", "target": "Pricing nav"}
          ]
        }
        """
    )
    return compile_segment(plan)


def test_plan_and_commit_logs_segment_events(event_log: EventLog):
    queue = CommitQueue(event_log=event_log)
    planned = queue.plan(_compiled_segment(), segment_id="seg-1")
    result = queue.commit(planned)

    assert result.accepted is True
    assert queue.size == 1
    assert queue.committed_speech_sec == planned.compiled.estimated_speech_sec

    planned_events = event_log.by_type(EventType.SEGMENT_PLANNED)
    committed_events = event_log.by_type(EventType.SEGMENT_COMMITTED)
    assert len(planned_events) == 1
    assert len(committed_events) == 1
    assert committed_events[0]["segment_id"] == "seg-1"
    assert committed_events[0]["payload"]["markers"][0]["type"] == "CUE"


def test_commit_rejects_when_hard_cap_would_be_exceeded(event_log: EventLog):
    queue = CommitQueue(event_log=event_log, policy=BufferPolicy(committed_max_sec=1.0))
    planned = queue.plan(_compiled_segment(), segment_id="seg-1")

    result = queue.commit(planned)

    assert result.accepted is False
    assert queue.size == 0
    assert event_log.by_type(EventType.SEGMENT_COMMITTED) == []


def test_pop_for_speech_logs_speaking_and_reduces_queue(event_log: EventLog):
    queue = CommitQueue(event_log=event_log)
    first = queue.plan(_compiled_segment(), segment_id="seg-1")
    second = queue.plan(_compiled_segment(), segment_id="seg-2")
    assert queue.commit(first).accepted is True
    assert queue.commit(second).accepted is True
    before = queue.committed_speech_sec

    popped = queue.pop_for_speech()

    assert popped == first
    assert queue.size == 1
    assert queue.committed_speech_sec == round(before - first.compiled.estimated_speech_sec, 2)
    speaking_events = event_log.by_type(EventType.SEGMENT_SPEAKING)
    assert speaking_events[0]["segment_id"] == "seg-1"


# ─── Plan 4 Task 1: discard ─────────────────────────────────────────────────

from showrunner.segment_plan import SegmentPlan  # noqa: E402


def _committed(queue: CommitQueue, segment_id: str, narration: str) -> str:
    compiled = compile_segment(SegmentPlan(title="t", narration=narration, cues=()))
    planned = queue.plan(compiled, segment_id=segment_id)
    queue.commit(planned)
    return segment_id


def test_discard_removes_committed_segment_and_updates_total() -> None:
    queue = CommitQueue()
    _committed(queue, "a", "First scene narration that is long enough to count.")
    _committed(queue, "b", "Second scene narration that is also sufficiently long.")
    before = queue.committed_speech_sec
    assert queue.size == 2

    removed = queue.discard("a")

    assert removed == 1
    assert queue.size == 1
    assert queue.peek_next_for_speech().segment_id == "b"
    assert queue.committed_speech_sec < before


def test_discard_missing_segment_is_noop() -> None:
    queue = CommitQueue()
    _committed(queue, "a", "Only scene narration that is long enough to count here.")
    assert queue.discard("does-not-exist") == 0
    assert queue.size == 1
