"""Event types for the showrunner event log."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4


class EventType(StrEnum):
    SHOW_STARTED = "show_started"
    SEGMENT_IDEA_CREATED = "segment_idea_created"
    SEGMENT_DRAFTED = "segment_drafted"
    SEGMENT_PLANNED = "segment_planned"
    SEGMENT_COMMITTED = "segment_committed"
    SEGMENT_SPEAKING = "segment_speaking"
    SEGMENT_COMPLETED = "segment_completed"
    SEGMENT_ABANDONED = "segment_abandoned"
    CUE_FIRED = "cue_fired"
    BROWSER_ACTION = "browser_action"
    MEMORY_COMPACTED = "memory_compacted"
    SHOW_STATE_SNAPSHOT = "show_state_snapshot"
    HEALTH_SAMPLE = "health_sample"
    ERROR = "error"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class StreamEvent:
    type: EventType
    payload: dict[str, Any]
    id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=utc_now_iso)
    segment_id: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type.value,
            "segment_id": self.segment_id,
            "created_at": self.created_at,
            "payload": self.payload,
        }

