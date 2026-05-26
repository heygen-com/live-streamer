"""Browser cue payload contract."""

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
    "press",
    "hotkey",
    "navigate_address_bar",
    "google_search",
    "wander",
    # Curiosity ops added in Phase B: navigate history and tab management
    # so the avatar can investigate a link and come back, or open a second
    # source for comparison.
    "back",
    "forward",
    "new_tab",
    "close_tab",
    "switch_tab",
    # GitHub repo reader ops (Diff C). The LLM picks `target` from the
    # enumerated `repo_map.anchors` list provided in the user message;
    # the director validates the anchor id exists; the executor resolves
    # the anchor's selector against the LIVE DOM at fire time. No frozen
    # geometry — if the anchor doesn't resolve, the executor falls back
    # safely (small scroll / no-op).
    "scroll_to_anchor",
})


class CuePayloadError(ValueError):
    """Raised when a cue payload is invalid."""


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

    return BrowserCue(
        op=op,
        target=_optional_string(data, "target"),
        value=_optional_string(data, "value"),
        lead_ms=_lead_ms(data.get("lead_ms", 0)),
    )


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
    if value < -5_000 or value > 5_000:
        raise CuePayloadError("cue field 'lead_ms' must be between -5000 and 5000")
    return value
