"""HeyGen Avatar Realtime V3 API client.

Calls the orchestrator needs:
  * create_text_stream_session — POST /v3/avatar-realtime
  * get_session_status         — GET  /v3/avatar-realtime/{stream_id}
  * append_text_delta          — POST /v3/avatar-realtime/{stream_id}/text
  * cancel_session             — POST /v3/avatar-realtime/{stream_id}/cancel

Auth header is `x-api-key`; the StandardAPIResponse envelope is unwrapped
here so callers see plain dicts. 5xx and network errors are bounded-retried
with exponential backoff; 4xx errors are raised immediately (programmer or
permanent failure — retrying changes nothing).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx


logger = logging.getLogger(__name__)


# ─── Exceptions ─────────────────────────────────────────────────────────────


class ApiError(Exception):
    """Non-retryable error from the API (4xx). Carries the parsed envelope."""

    def __init__(self, status_code: int, code: str | None, message: str, body: dict[str, Any]):
        super().__init__(f"HeyGen API {status_code} {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.body = body


class TransientError(Exception):
    """Retry-safe error: 5xx, timeout, connection failure."""


# ─── Parsed response objects ────────────────────────────────────────────────


@dataclass(frozen=True)
class SessionStatus:
    """Parsed GET /v3/avatar-realtime/{stream_id} response (the `data` payload)."""

    stream_id: str
    status: str  # "pending" | "streaming" | "completed" | "error"
    hls_url: str | None
    error_message: str | None
    end_reason: str | None
    raw: dict[str, Any]


# ─── Client ─────────────────────────────────────────────────────────────────


class ApiClient:
    """One AsyncClient instance, reused across all calls for connection pooling.

    Caller owns lifecycle: use as `async with ApiClient(...) as client:` or
    call `aclose()` explicitly at shutdown.
    """

    # Retry policy: 3 attempts at 0.5s, 1.0s, 2.0s. The 5th-percentile
    # session.create round-trip on canary is ~300ms; backoff that starts at
    # 500ms gives one transient blip ~ one retry's worth of grace.
    _MAX_ATTEMPTS = 3
    _BASE_BACKOFF_SEC = 0.5

    # Per-request timeouts. POST /text returns inside ~100ms typical; the
    # generous timeout absorbs occasional canary latency without retrying
    # too aggressively.
    _CONNECT_TIMEOUT = 5.0
    _READ_TIMEOUT = 15.0

    def __init__(self, base_url: str, api_key: str):
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            timeout=httpx.Timeout(connect=self._CONNECT_TIMEOUT, read=self._READ_TIMEOUT, write=10.0, pool=5.0),
        )

    async def __aenter__(self) -> "ApiClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ─── Endpoints ──────────────────────────────────────────────────────

    async def create_text_stream_session(
        self,
        *,
        avatar_id: str,
        voice_id: str,
        seed_text: str,
    ) -> str:
        """POST /v3/avatar-realtime — returns the new stream_id.

        The `text` field is required and must be non-empty (DTO `min_length=1`,
        movio/api_service/app/api_types/avatar_realtime_v3_dto.py:49-51).
        """
        body = {
            "type": "text_stream",
            "avatar_id": avatar_id,
            "voice_id": voice_id,
            "text": seed_text,
        }
        logger.info("api.create_session.request", extra={"avatar_id": avatar_id, "voice_id": voice_id})
        data = await self._request("POST", "/v3/avatar-realtime", json=body, expect_status=(200, 201))
        stream_id = data["stream_id"]
        logger.info("api.create_session.ok", extra={"stream_id": stream_id})
        return stream_id

    async def get_session_status(self, stream_id: str) -> SessionStatus:
        """GET /v3/avatar-realtime/{stream_id}. Returns parsed status."""
        data = await self._request("GET", f"/v3/avatar-realtime/{stream_id}", expect_status=(200,))
        return SessionStatus(
            stream_id=data.get("stream_id", stream_id),
            status=data["status"],
            hls_url=data.get("hls_url"),
            error_message=data.get("error_message"),
            end_reason=data.get("end_reason"),
            raw=data,
        )

    async def append_text_delta(self, stream_id: str, delta: str, final: bool = False) -> int:
        """POST /v3/avatar-realtime/{stream_id}/text. Returns server `buffered_bytes`.

        Empty delta is allowed only when final=True (DTO validator at
        avatar_realtime_v3_dto.py:111-115). Caller enforces this.
        """
        body = {"delta": delta, "final": final}
        data = await self._request(
            "POST",
            f"/v3/avatar-realtime/{stream_id}/text",
            json=body,
            expect_status=(200, 202),
        )
        # buffered_bytes is monotonically cumulative — see
        # movio/api_service/app/service/avatar_realtime_text_stream.py:93.
        # Audit-only; do not use for runway math.
        return int(data["buffered_bytes"])

    async def cancel_session(self, stream_id: str) -> bool:
        """POST /v3/avatar-realtime/{stream_id}/cancel.

        This is the hard-abort path added in the HeyGen #37607 reference
        update. Prefer `append_text_delta(..., final=True)` for a clean
        finish; use cancel as a best-effort cleanup/fallback when an unlimited
        idle-timeout session must not linger.
        """
        data = await self._request(
            "POST",
            f"/v3/avatar-realtime/{stream_id}/cancel",
            expect_status=(200, 202),
        )
        return bool(data.get("cancelled", False))

    # ─── Transport ──────────────────────────────────────────────────────

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        expect_status: tuple[int, ...] = (200,),
    ) -> dict[str, Any]:
        """One request with bounded retries on transient errors. Returns the
        unwrapped `data` payload of the StandardAPIResponse envelope."""
        last_transient: Exception | None = None
        for attempt in range(self._MAX_ATTEMPTS):
            try:
                resp = await self._client.request(method, path, json=json)
            except (httpx.TimeoutException, httpx.NetworkError) as e:
                last_transient = e
                logger.warning(
                    "api.request.network_error",
                    extra={"method": method, "path": path, "attempt": attempt + 1, "error": str(e)},
                )
                await self._sleep_backoff(attempt)
                continue

            if 500 <= resp.status_code < 600:
                last_transient = TransientError(f"{resp.status_code} {resp.text[:200]}")
                logger.warning(
                    "api.request.server_error",
                    extra={"method": method, "path": path, "status": resp.status_code, "attempt": attempt + 1},
                )
                await self._sleep_backoff(attempt)
                continue

            return self._parse_response(method, path, resp, expect_status)

        # Exhausted attempts.
        raise TransientError(f"{method} {path} failed after {self._MAX_ATTEMPTS} attempts: {last_transient}")

    async def _sleep_backoff(self, attempt: int) -> None:
        delay = self._BASE_BACKOFF_SEC * (2 ** attempt)
        await asyncio.sleep(delay)

    def _parse_response(
        self,
        method: str,
        path: str,
        resp: httpx.Response,
        expect_status: tuple[int, ...],
    ) -> dict[str, Any]:
        """Unwrap StandardAPIResponse envelope, surfacing API errors as ApiError."""
        try:
            envelope = resp.json()
        except ValueError:
            envelope = {}

        if resp.status_code in expect_status:
            data = envelope.get("data")
            if not isinstance(data, dict):
                raise ApiError(
                    status_code=resp.status_code,
                    code="malformed_response",
                    message=f"Expected envelope with `data` object, got: {envelope!r}",
                    body=envelope,
                )
            return data

        # 4xx: not retryable. Parse the StandardAPIError envelope.
        err = envelope.get("error", {}) if isinstance(envelope, dict) else {}
        code = err.get("code") if isinstance(err, dict) else None
        message = err.get("message") if isinstance(err, dict) else resp.text[:200]
        raise ApiError(
            status_code=resp.status_code,
            code=code,
            message=message or "<no message>",
            body=envelope if isinstance(envelope, dict) else {},
        )
