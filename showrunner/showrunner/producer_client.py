"""Adapter from committed showrunner segments to Module 1's producer API."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .commit_queue import PlannedSegment


class ProducerClientError(RuntimeError):
    """Raised when Module 1 rejects or cannot accept a segment."""


@dataclass(frozen=True)
class ProducerAppendResult:
    accepted: bool
    runway_sec: float
    queue_depth_sentences: int
    sentences_enqueued: int
    session_id: str | None
    buffered_bytes: int | None = None
    runway_before_sec: float | None = None
    reason: str | None = None


class ProducerClient:
    def __init__(self, *, base_url: str, transport: httpx.AsyncBaseTransport | None = None, direct_mode: bool = True):
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(connect=3.0, read=10.0, write=5.0, pool=3.0),
            transport=transport,
        )
        self._direct_mode = direct_mode
        self._direct_mode_enabled = False

    async def __aenter__(self) -> "ProducerClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def append_segment(self, segment: PlannedSegment, *, max_runway_sec: float = 30.0) -> ProducerAppendResult:
        await self._ensure_direct_mode()
        # Send the FULL narration (with [deadpan]/[laughs]/etc bracket tags)
        # to HeyGen so its TTS can interpret them as prosody hints. This
        # was previously stripped because a 2026-05-28 10:42 run had
        # HeyGen pronounce "[deadpan]" as a literal word — but that may
        # have been a voice-id-specific issue. Operator wants to test
        # again on production with the current voice id.
        #
        # DEFENSE-IN-DEPTH: The /producer/words SSE proxy in
        # stream_orchestrator now strips bracket-only word events from
        # the captions stream (see _strip_bracket_words_from_chunk in
        # http_server.py). So even if HeyGen DOES emit "[deadpan]" as a
        # spoken word, the captions overlay stays clean. If the avatar
        # ALSO speaks it audibly, switch back to word_tracking_text.
        #
        # Marker char_offsets are still computed against word_tracking_text
        # (the stripped version) in compile_segment(). For HeyGen's
        # word-stream alignment to find anchored markers, the script we
        # send and the marker coordinate space need to align after
        # HeyGen's own tag handling. If HeyGen interprets tags (doesn't
        # speak them, doesn't emit them as word events), the spaces
        # collapse cleanly and offsets line up. If HeyGen speaks them,
        # markers will drift by ~9 chars per tag — which is observable
        # in the marker_alignment_drift_ms metric (>100ms = WARN, >1000ms
        # = ERROR). Watch that metric on the first run with this change.
        payload = {
            "script": segment.compiled.spoken_text,
            "markers": [marker.to_json_record() for marker in segment.compiled.markers],
            "segment_id": segment.segment_id,
            "max_runway_sec": max_runway_sec,
        }
        try:
            response = await self._client.post("/producer/push_segment", json=payload)
        except httpx.HTTPError as e:
            raise ProducerClientError(f"producer push_segment failed: {type(e).__name__}: {e}") from e
        if response.status_code == 409:
            data = response.json()
            if isinstance(data, dict) and data.get("reason") in {
                "runway_above_direct_push_threshold",
                "player_clock_not_ready",
                # RC-1: HeyGen destroyed the session (404). Soft, like the
                # readiness states — surface it as a result so the pusher defers
                # and retries until M1 swaps in a fresh session, rather than
                # raising → counted as a browser failure → alarm storm.
                "session_remote_gone",
            }:
                return _append_result(data)
        if response.status_code >= 400:
            raise ProducerClientError(f"producer push_segment rejected with HTTP {response.status_code}: {response.text[:200]}")
        return _append_result(response.json())

    async def runway(self) -> dict[str, Any]:
        await self._ensure_direct_mode()
        try:
            response = await self._client.get("/producer/runway")
        except httpx.HTTPError as e:
            raise ProducerClientError(f"producer runway failed: {type(e).__name__}: {e}") from e
        if response.status_code >= 400:
            raise ProducerClientError(f"producer runway rejected with HTTP {response.status_code}: {response.text[:200]}")
        data = response.json()
        if not isinstance(data, dict):
            raise ProducerClientError("producer runway response must be a JSON object")
        return data

    async def _ensure_direct_mode(self) -> None:
        if not self._direct_mode or self._direct_mode_enabled:
            return
        try:
            response = await self._client.post("/producer/direct_mode", json={"enabled": True})
        except httpx.HTTPError as e:
            raise ProducerClientError(f"producer direct_mode failed: {type(e).__name__}: {e}") from e
        if response.status_code >= 400:
            raise ProducerClientError(f"producer direct_mode rejected with HTTP {response.status_code}: {response.text[:200]}")
        self._direct_mode_enabled = True


def _append_result(data: Any) -> ProducerAppendResult:
    if not isinstance(data, dict):
        raise ProducerClientError("producer append response must be a JSON object")
    return ProducerAppendResult(
        accepted=bool(data.get("accepted")),
        runway_sec=float(data.get("runway_sec", 0.0)),
        queue_depth_sentences=int(data.get("queue_depth_sentences", 0)),
        sentences_enqueued=int(data.get("sentences_enqueued", 0)),
        session_id=data.get("session_id") if isinstance(data.get("session_id"), str) else None,
        buffered_bytes=int(data["buffered_bytes"]) if isinstance(data.get("buffered_bytes"), int) else None,
        runway_before_sec=float(data["runway_before_sec"]) if isinstance(data.get("runway_before_sec"), (int, float)) else None,
        reason=data.get("reason") if isinstance(data.get("reason"), str) else None,
    )
