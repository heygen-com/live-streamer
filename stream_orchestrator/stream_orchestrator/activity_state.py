"""Module 3 integration state — marker-event buffer + SSE broadcast hub.

This lives in Module 1's package because Module 1 is the broker between
Module 2 (which observes markers via word_tracker) and Module 3 (which
renders the activity screen). Module 1 itself doesn't read these events;
it only buffers + broadcasts.

The state object is single-instance per Module 1 daemon, constructed at
boot and passed to http_server.build_app().

Design:
- A bounded in-memory event buffer preserves marker order for connected
  SSE clients. This matters for browser-control cues: two timed actions
  may land inside one poll interval, and neither should overwrite the
  other.
- `last_event` remains available as a snapshot for newly connected
  clients and the existing activity-screen UI.
- A monotonic `version` int increments on every new event. SSE
  subscribers track the last version they emitted and poll the buffer
  on a tight cycle. Same pattern as /control/sessions, but ordered.
- `cache_key` is computed server-side for SEG_START per the
  MODULE_3_ARCHITECTURE.md §5 signoff:
  `sha1(repo_url.strip().lower())[:16]`. Generic cue markers keep
  cache_key=None and pass their payload through unchanged.

Thread-safety / async-safety: writes happen from a single FastAPI
endpoint handler (POST /producer/marker_fired) under the event loop's
serialized execution. Reads happen from concurrent SSE generator
coroutines, also on the same event loop. No locking required.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import NamedTuple


logger = logging.getLogger(__name__)


_CACHE_KEY_LEN_HEX = 16


def cache_key_for(repo_url: str) -> str:
    """SHA1-prefix of the repo URL. Stable across processes and OS — used
    by both Module 1 (when serving /activity/screenshot/{key}.png) and
    Module 3 (when writing screenshots to the cache dir).

    Normalized: leading/trailing whitespace stripped, lowercased. Two
    URLs that differ only in case or surrounding whitespace produce the
    same key — useful since markers may carry URLs that aren't perfectly
    normalized."""
    digest = hashlib.sha1(repo_url.strip().lower().encode("utf-8")).hexdigest()
    return digest[:_CACHE_KEY_LEN_HEX]


@dataclass(frozen=True)
class MarkerEvent:
    """One marker event broadcast to /activity/segments subscribers.

    Frozen so it can be safely passed between async tasks without
    accidental mutation."""

    marker_type: str        # SEG_START | SEG_END | VIEW | HIGHLIGHT | CUE
    payload: str | None     # marker payload, if any. CUE payload is JSON text.
    repo_url: str | None    # full GitHub URL on SEG_START; optional context otherwise
    segment_id: str
    cache_key: str | None   # sha1-prefix for SEG_START; None for cue markers
    at_wall_ms: float | None = None  # wall-clock fire instant (ms); for marker→exec lag

    def to_payload(self) -> dict:
        """Shape sent in the SSE event's `data:` field. Includes all
        fields by name so the HTML doesn't have to know about which
        marker types carry which fields."""
        return {
            "marker_type": self.marker_type,
            "payload": self.payload,
            "repo_url": self.repo_url,
            "segment_id": self.segment_id,
            "cache_key": self.cache_key,
            "at_wall_ms": self.at_wall_ms,
        }


class VersionedMarkerEvent(NamedTuple):
    version: int
    event: MarkerEvent


class ActivityState:
    """Bounded marker buffer + version counter for /activity/segments SSE.

    Module 1 holds one instance. Marker POSTs call `record(...)`;
    /activity/segments SSE generators read `last_event`, `version`, and
    ordered events since their last emitted version."""

    def __init__(self, *, max_events: int = 512) -> None:
        self._last_event: MarkerEvent | None = None
        self._version: int = 0
        self._events: list[VersionedMarkerEvent] = []
        self._max_events = max(1, max_events)

    @property
    def last_event(self) -> MarkerEvent | None:
        return self._last_event

    @property
    def version(self) -> int:
        return self._version

    def events_after(self, version: int) -> list[VersionedMarkerEvent]:
        """Return buffered events with version greater than `version`.

        If the caller is older than the retained buffer, this returns the
        retained suffix. SSE clients are live consumers, so losing events
        older than the cap is acceptable; losing events inside one poll
        interval is not.
        """
        return [item for item in self._events if item.version > version]

    def recent_events(self, *, limit: int = 50) -> list[VersionedMarkerEvent]:
        """Return the latest retained marker events for operator/debug UIs."""
        safe_limit = max(1, int(limit))
        return self._events[-safe_limit:]

    def record(
        self,
        *,
        marker_type: str,
        payload: str | None,
        repo_url: str | None,
        segment_id: str,
        at_wall_ms: float | None = None,
    ) -> MarkerEvent:
        """Buffer a new marker event. Computes cache_key for SEG_START
        events (None for SEG_END). Increments version so SSE
        subscribers see a new state on their next poll. Returns the
        recorded event for logging."""
        ck = cache_key_for(repo_url) if (marker_type == "SEG_START" and repo_url) else None
        event = MarkerEvent(
            marker_type=marker_type,
            payload=payload,
            repo_url=repo_url,
            segment_id=segment_id,
            cache_key=ck,
            at_wall_ms=at_wall_ms,
        )
        self._version += 1
        self._last_event = event
        self._events.append(VersionedMarkerEvent(self._version, event))
        if len(self._events) > self._max_events:
            self._events = self._events[-self._max_events:]
        logger.info(
            "activity_state.marker_recorded",
            extra={
                "marker_type": marker_type,
                "repo_url": repo_url,
                "segment_id": segment_id,
                "cache_key": ck,
                "version": self._version,
            },
        )
        return event
