"""Convert stream marker events into browser cues."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .cues import BrowserCue, CuePayloadError, parse_payload


@dataclass(frozen=True)
class CueEvent:
    cue: BrowserCue
    segment_id: str | None
    marker_type: str
    raw_event: dict[str, Any]


def cue_event_from_marker(event: dict[str, Any]) -> CueEvent | None:
    """Map Module-1 `/activity/segments` events to executable cues.

    Returns None for marker types that are not browser actions.
    """
    marker_type = str(event.get("marker_type") or "")
    payload = event.get("payload")
    segment_id = event.get("segment_id")

    if marker_type == "CUE":
        if not isinstance(payload, str):
            raise CuePayloadError("CUE marker payload must be a JSON string")
        cue = parse_payload(payload)
    elif marker_type == "HIGHLIGHT":
        if not isinstance(payload, str) or not payload.strip():
            return None
        cue = BrowserCue(op="highlight", target=payload.strip())
    elif marker_type == "VIEW":
        if not isinstance(payload, str) or not payload.strip():
            return None
        cue = BrowserCue(op="point", target=payload.strip())
    else:
        return None

    return CueEvent(
        cue=cue,
        segment_id=segment_id if isinstance(segment_id, str) else None,
        marker_type=marker_type,
        raw_event=event,
    )

