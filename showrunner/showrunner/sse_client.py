"""SSE subscriber for orchestrator activity marker events."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any


logger = logging.getLogger(__name__)


def segments_url(orchestrator_base_url: str) -> str:
    return f"{orchestrator_base_url.rstrip('/')}/activity/segments"


def decode_segment_change(event_name: str, data: str) -> dict[str, Any] | None:
    if event_name != "segment_change":
        return None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        logger.warning("sse_client.bad_json", extra={"data": data[:200]})
        return None
    if not isinstance(payload, dict):
        logger.warning("sse_client.bad_payload_type", extra={"payload_type": type(payload).__name__})
        return None
    return payload


async def subscribe_segments(
    *,
    orchestrator_base_url: str,
    initial_backoff_sec: float = 1.0,
    max_backoff_sec: float = 30.0,
) -> AsyncIterator[dict[str, Any]]:
    """Yield `/activity/segments` marker events with reconnect backoff.

    This is the runtime bridge from the proven HeyGen/word-timestamp path to
    the showrunner browser-control path.
    """
    try:
        import httpx
        from httpx_sse import aconnect_sse
    except Exception as e:  # pragma: no cover - environment dependent
        raise RuntimeError(f"showrunner SSE support requires httpx and httpx-sse: {e}") from e

    url = segments_url(orchestrator_base_url)
    backoff = initial_backoff_sec

    while True:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)) as client:
                async with aconnect_sse(client, "GET", url) as event_source:
                    logger.info("sse_client.connected", extra={"url": url})
                    async for sse_event in event_source.aiter_sse():
                        payload = decode_segment_change(sse_event.event, sse_event.data)
                        if payload is None:
                            continue
                        backoff = initial_backoff_sec
                        yield payload
        except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError) as e:
            logger.warning(
                "sse_client.transport_error",
                extra={"error_type": type(e).__name__, "error": str(e), "next_backoff_sec": backoff},
            )
        except asyncio.CancelledError:
            logger.info("sse_client.cancelled")
            return
        except Exception:
            logger.exception("sse_client.unexpected", extra={"next_backoff_sec": backoff})

        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, max_backoff_sec)
