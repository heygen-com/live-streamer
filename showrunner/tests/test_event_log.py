from pathlib import Path

import pytest

from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent, utc_now_iso


@pytest.fixture
def event_log(tmp_path: Path):
    log = EventLog(tmp_path / "showrunner.db")
    log.open()
    try:
        yield log
    finally:
        log.close()


def test_appends_and_reads_recent_events(event_log: EventLog):
    event = event_log.append(
        StreamEvent(
            type=EventType.SEGMENT_COMMITTED,
            segment_id="seg-1",
            payload={"title": "pricing page audit"},
        )
    )

    recent = event_log.recent(limit=1)

    assert recent == [
        {
            "id": event.id,
            "type": "segment_committed",
            "segment_id": "seg-1",
            "created_at": event.created_at,
            "payload": {"title": "pricing page audit"},
        }
    ]


def test_filters_by_type(event_log: EventLog):
    event_log.append(StreamEvent(type=EventType.HEALTH_SAMPLE, payload={"runway": 31}))
    committed = event_log.append(StreamEvent(type=EventType.SEGMENT_COMMITTED, segment_id="seg-1", payload={}))

    rows = event_log.by_type(EventType.SEGMENT_COMMITTED)

    assert [row["id"] for row in rows] == [committed.id]


def test_latest_segment_state_returns_newest_event_for_segment(event_log: EventLog):
    event_log.append(StreamEvent(type=EventType.SEGMENT_COMMITTED, segment_id="seg-1", payload={}))
    latest = event_log.append(StreamEvent(type=EventType.SEGMENT_SPEAKING, segment_id="seg-1", payload={"runway": 22}))

    row = event_log.latest_segment_state("seg-1")

    assert row is not None
    assert row["id"] == latest.id
    assert row["type"] == "segment_speaking"


def test_memory_snapshots_are_upserted(event_log: EventLog):
    first = utc_now_iso()
    second = utc_now_iso()
    event_log.upsert_memory_snapshot(key="recent", updated_at=first, summary="old")
    event_log.upsert_memory_snapshot(key="recent", updated_at=second, summary="new", source_event_id="evt-1")

    snapshots = event_log.memory_snapshots()

    assert snapshots["recent"] == {
        "updated_at": second,
        "summary": "new",
        "source_event_id": "evt-1",
    }
