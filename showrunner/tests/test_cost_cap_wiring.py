"""CostCap wiring into AnthropicSceneClient.

The module-level CostCap behavior (counter, persistence, 80%/100% alerts)
is tested in `test_cost_cap.py`. THIS file pins the wiring boundary:

- The gate (`should_block()`) fires BEFORE the API call so an exhausted
  budget never bills another token.
- A blocked call raises `ScenePlannerError("cost_cap_blocked")` so the
  existing `FailoverScenePlanner` cleanly drops to the safe-fallback
  client (same exception path the showrunner already handles).
- After a successful response, `record_usage(input_tokens=, output_tokens=)`
  is called with the SDK's reported counts — for BOTH `complete()` and
  `complete_stream()` paths.
- Default (no cost_cap supplied) is byte-for-byte unchanged: no gate,
  no record call.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from showrunner.llm_scene_planner import (
    AnthropicSceneClient,
    ScenePlannerError,
    _record_cost_cap_usage,
)


class _FakeCostCap:
    """Just enough to assert: a should_block return value + a recorded
    list of `record_usage` calls. Mirrors CostCap's public surface so
    the production wiring exercises the real call shape."""

    def __init__(self, *, block: bool = False) -> None:
        self._block = block
        self.calls: list[dict] = []

    def should_block(self) -> bool:
        return self._block

    def record_usage(self, *, input_tokens: int = 0, output_tokens: int = 0) -> None:
        self.calls.append({"input_tokens": input_tokens, "output_tokens": output_tokens})


# ─── helpers: build anthropic responses without real network ────────


def _sse_event(event_type: str, data: dict) -> bytes:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n".encode()


def _build_anthropic_sse(text: str, *, input_tokens: int = 100, output_tokens: int | None = None) -> bytes:
    """Minimal anthropic SSE stream — message_start with input_tokens in
    usage, one content_block_delta with the full text, message_delta
    with output_tokens, message_stop."""
    out = output_tokens if output_tokens is not None else len(text)
    parts = [
        _sse_event("message_start", {
            "type": "message_start",
            "message": {
                "id": "msg_test", "type": "message", "role": "assistant",
                "content": [], "model": "claude-sonnet-4-6",
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        }),
        _sse_event("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        _sse_event("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _sse_event("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": out},
        }),
        _sse_event("message_stop", {"type": "message_stop"}),
    ]
    return b"".join(parts)


def _non_stream_response(text: str, *, input_tokens: int = 50, output_tokens: int = 30) -> httpx.Response:
    """A non-streaming /v1/messages response in the shape the SDK
    parses. `usage.input_tokens` + `usage.output_tokens` are what we
    care about — that's what record_usage reads."""
    body = {
        "id": "msg_test", "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "model": "claude-sonnet-4-6",
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
    return httpx.Response(200, json=body, headers={"anthropic-request-id": "req_test"})


def _client_with_mock(handler) -> AnthropicSceneClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url="https://api.anthropic.com")
    return AnthropicSceneClient(
        api_key="sk-test-fake-key",
        model="claude-sonnet-4-6",
        max_retries=0,
        http_client=http_client,
    )


# ─── tests: gate fires BEFORE the network ───────────────────────────


@pytest.mark.asyncio
async def test_complete_raises_when_cost_cap_blocks_and_does_not_call_api() -> None:
    """Cap exhausted → ScenePlannerError BEFORE any HTTP call. The
    handler asserts it was never invoked — if the gate is missing the
    test still produces useful failure output (we'd see request_count > 0)."""
    request_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        request_count["n"] += 1
        return _non_stream_response("should not reach here")

    client = _client_with_mock(handler)
    client.cost_cap = _FakeCostCap(block=True)

    with pytest.raises(ScenePlannerError) as exc:
        await client.complete(system="x", messages=[{"role": "user", "content": "y"}])

    assert "cost_cap_blocked" in str(exc.value)
    assert request_count["n"] == 0  # the gate must short-circuit BEFORE the wire


@pytest.mark.asyncio
async def test_complete_stream_raises_when_cost_cap_blocks_and_does_not_call_api() -> None:
    """Same gate semantics for the streaming path. An exhausted budget
    must NOT open an SSE connection."""
    request_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        request_count["n"] += 1
        return httpx.Response(200, content=_build_anthropic_sse("nope"))

    client = _client_with_mock(handler)
    client.cost_cap = _FakeCostCap(block=True)

    with pytest.raises(ScenePlannerError) as exc:
        async for _ in client.complete_stream(system="x", messages=[{"role": "user", "content": "y"}]):
            pass

    assert "cost_cap_blocked" in str(exc.value)
    assert request_count["n"] == 0


# ─── tests: record_usage fires on success ───────────────────────────


@pytest.mark.asyncio
async def test_complete_records_usage_after_successful_response() -> None:
    """Happy path: cap not blocked, API returns a real Message with
    usage. record_usage MUST see exactly those token counts so the
    operator's budget tracking matches the actual bill."""
    def handler(request: httpx.Request) -> httpx.Response:
        return _non_stream_response("Hello.", input_tokens=123, output_tokens=45)

    client = _client_with_mock(handler)
    cap = _FakeCostCap(block=False)
    client.cost_cap = cap

    text = await client.complete(system="x", messages=[{"role": "user", "content": "y"}])
    assert text == "Hello."

    assert cap.calls == [{"input_tokens": 123, "output_tokens": 45}]


@pytest.mark.asyncio
async def test_complete_stream_records_usage_from_final_message() -> None:
    """The streaming SDK reports usage on `message_start` (input_tokens)
    and `message_delta` (output_tokens). `stream.get_final_message()`
    after iteration completes gives us both — that's what the wiring
    pulls into CostCap."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_build_anthropic_sse("Hi there.", input_tokens=77, output_tokens=22),
            headers={"content-type": "text/event-stream"},
        )

    client = _client_with_mock(handler)
    cap = _FakeCostCap(block=False)
    client.cost_cap = cap

    collected = []
    async for chunk in client.complete_stream(system="x", messages=[{"role": "user", "content": "y"}]):
        collected.append(chunk)
    assert "".join(collected) == "Hi there."

    # Streaming records exactly once, after the stream closes.
    assert len(cap.calls) == 1
    rec = cap.calls[0]
    assert rec["input_tokens"] == 77
    assert rec["output_tokens"] == 22


# ─── tests: no cost_cap supplied → no change in behavior ───────────


@pytest.mark.asyncio
async def test_complete_with_no_cost_cap_skips_gate_and_record() -> None:
    """The default (cost_cap=None) MUST be byte-for-byte unchanged
    from the pre-CostCap behavior — no should_block call, no record
    call. This guards every existing test that constructs an
    AnthropicSceneClient without thinking about cost_cap."""
    def handler(request: httpx.Request) -> httpx.Response:
        return _non_stream_response("Hi.", input_tokens=10, output_tokens=5)

    client = _client_with_mock(handler)  # cost_cap defaults to None
    assert client.cost_cap is None

    text = await client.complete(system="x", messages=[{"role": "user", "content": "y"}])
    assert text == "Hi."  # works the same as before


# ─── tests: _record_cost_cap_usage helper is fail-safe ─────────────


def test_record_cost_cap_usage_swallows_missing_usage_attr() -> None:
    """If a future SDK rev drops `.usage` (or renames it), accounting
    MUST log + skip — never crash the show. Pass a bare object with no
    usage attr and assert no exception escapes."""
    cap = _FakeCostCap()

    class _FakeResponse:
        pass

    _record_cost_cap_usage(cap, _FakeResponse())  # must NOT raise
    assert cap.calls == []  # nothing recorded — no usage to read


def test_record_cost_cap_usage_swallows_record_failure() -> None:
    """If CostCap.record_usage itself raises (defensive), the wiring
    must catch it. The CostCap module's own record_usage IS fail-safe,
    but this protects against a future fake that isn't."""
    class _RaisingCap:
        def record_usage(self, **_):
            raise RuntimeError("disk full")

    class _Response:
        class usage:
            input_tokens = 10
            output_tokens = 5

    _record_cost_cap_usage(_RaisingCap(), _Response())  # must NOT raise
