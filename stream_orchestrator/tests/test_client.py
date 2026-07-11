from unittest.mock import AsyncMock

import pytest

from stream_orchestrator.client import ApiClient


@pytest.mark.asyncio
async def test_cancel_session_posts_new_cancel_endpoint() -> None:
    client = ApiClient("https://api.test", "test-key")
    client._request = AsyncMock(return_value={"stream_id": "s1", "cancelled": True})  # type: ignore[method-assign]
    try:
        cancelled = await client.cancel_session("s1")
    finally:
        await client.aclose()

    assert cancelled is True
    client._request.assert_awaited_once_with(  # type: ignore[attr-defined]
        "POST",
        "/v3/avatar-realtime/s1/cancel",
        expect_status=(200, 202),
    )


@pytest.mark.asyncio
async def test_cancel_session_treats_terminal_noop_as_false() -> None:
    client = ApiClient("https://api.test", "test-key")
    client._request = AsyncMock(return_value={"stream_id": "s1", "cancelled": False})  # type: ignore[method-assign]
    try:
        cancelled = await client.cancel_session("s1")
    finally:
        await client.aclose()

    assert cancelled is False
