"""Browser cue contract for timed visual actions.

The cue payload is intentionally small JSON embedded in a marker:

    [CUE: {"op":"highlight","target":"pricing limits column","lead_ms":-300}]

Markers provide the timing anchor. This module validates only the action
payload; `word_tracker` maps the marker's char_offset to HeyGen word
timestamps and applies `lead_ms` when scheduling the downstream event.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


ALLOWED_OPS = frozenset({
    "navigate",
    "click",
    "scroll",
    "highlight",
    "point",
    "type",
    "wait",
    "navigate_address_bar",
    "google_search",
    "google_visit",
    "wander",
    "back",
    "forward",
    "new_tab",
    "close_tab",
    "switch_tab",
    "scroll_to_anchor",
    "scroll_to_element",
    # 2026-06-02: reading-scan cursor op (kept in sync with showrunner/cues.py
    # so word_tracker's parse_payload accepts the marker payload).
    "read_scan",
})

_MIN_LEAD_MS = -5_000
_MAX_LEAD_MS = 5_000


class CuePayloadError(ValueError):
    """Raised when a CUE marker payload is not valid v1 cue JSON."""


@dataclass(frozen=True)
class BrowserCue:
    op: str
    target: str | None = None
    value: str | None = None
    lead_ms: int = 0

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": self.op, "lead_ms": self.lead_ms}
        if self.target is not None:
            payload["target"] = self.target
        if self.value is not None:
            payload["value"] = self.value
        return payload


def parse_payload(raw: str) -> BrowserCue:
    """Parse and validate the JSON inside a `[CUE: ...]` marker."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CuePayloadError(f"cue payload must be valid JSON: {e.msg}") from e

    if not isinstance(data, dict):
        raise CuePayloadError("cue payload must be a JSON object")

    op = data.get("op")
    if not isinstance(op, str) or not op.strip():
        raise CuePayloadError("cue payload requires non-empty string field 'op'")
    op = op.strip()
    if op not in ALLOWED_OPS:
        raise CuePayloadError(f"unsupported cue op '{op}'")

    target = _optional_string(data, "target")
    value = _optional_string(data, "value")
    lead_ms = _lead_ms(data.get("lead_ms", 0))
    return BrowserCue(op=op, target=target, value=value, lead_ms=lead_ms)


def _optional_string(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CuePayloadError(f"cue field '{key}' must be a string when present")
    value = value.strip()
    return value or None


def _lead_ms(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CuePayloadError("cue field 'lead_ms' must be an integer")
    if value < _MIN_LEAD_MS or value > _MAX_LEAD_MS:
        raise CuePayloadError("cue field 'lead_ms' must be between -5000 and 5000")
    return value
