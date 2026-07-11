from pathlib import Path

import pytest

from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.memory import MemoryCompactionConfig, build_prompt_memory, compact_memory


@pytest.fixture
def event_log(tmp_path: Path):
    log = EventLog(tmp_path / "events.db")
    log.open()
    try:
        yield log
    finally:
        log.close()


def test_build_prompt_memory_uses_snapshots_and_fallbacks():
    rendered = build_prompt_memory(
        current_state="Speaking about a docs page.",
        snapshots={
            "recent": {"summary": "Last segment opened the pricing page.", "updated_at": "now", "source_event_id": None},
            "durable_rules": {"summary": "Never commit stale chat.", "updated_at": "now", "source_event_id": None},
        },
    ).render()

    assert "CURRENT STATE:\nSpeaking about a docs page." in rendered
    assert "RECENT MEMORY:\nLast segment opened the pricing page." in rendered
    assert "LONG MEMORY:\nNo long-running summary yet." in rendered
    assert "DURABLE RULES:\nNever commit stale chat." in rendered


def test_compact_memory_writes_recent_and_long_snapshots(event_log: EventLog):
    event_log.append(
        StreamEvent(
            type=EventType.SEGMENT_COMMITTED,
            segment_id="seg-1",
            payload={"title": "Realtime Path", "estimated_speech_sec": 12.5},
        )
    )
    event_log.append(
        StreamEvent(
            type=EventType.BROWSER_ACTION,
            segment_id="seg-1",
            payload={"cue": {"op": "highlight", "target": "Timestamp"}},
        )
    )
    event_log.append(
        StreamEvent(
            type=EventType.ERROR,
            segment_id="seg-1",
            payload={"kind": "page_blocked_after_navigation", "reason": "automation challenge"},
        )
    )

    memory = compact_memory(event_log, current_state="Preparing the next browser scene.")
    rendered = memory.render()
    snapshots = event_log.memory_snapshots()

    assert "CURRENT STATE:\nPreparing the next browser scene." in rendered
    assert "Committed Realtime Path" in snapshots["recent"]["summary"]
    assert "Browser highlight on Timestamp." in snapshots["recent"]["summary"]
    assert "Error page_blocked_after_navigation" in snapshots["recent"]["summary"]
    assert "segment_committed=1" in snapshots["long"]["summary"]
    assert "browser_action=1" in snapshots["long"]["summary"]
    assert snapshots["recent"]["source_event_id"] == snapshots["long"]["source_event_id"]
    assert event_log.by_type(EventType.MEMORY_COMPACTED)[0]["payload"]["recent_event_count"] == 3


def test_compact_memory_bounds_recent_items(event_log: EventLog):
    for index in range(4):
        event_log.append(
            StreamEvent(
                type=EventType.BROWSER_ACTION,
                payload={"cue": {"op": "highlight", "target": f"target-{index}"}},
            )
        )

    memory = compact_memory(
        event_log,
        current_state="Running.",
        config=MemoryCompactionConfig(recent_event_limit=10, recent_item_limit=2),
    )

    assert "target-0" not in memory.recent_summary
    assert "target-1" not in memory.recent_summary
    assert "target-2" in memory.recent_summary
    assert "target-3" in memory.recent_summary
