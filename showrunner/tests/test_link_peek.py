"""Plan §7+§8 Task 4: peek_link — httpx fetch with size + time caps.

Uses respx to mock the network at the httpx transport layer. Every path
(200 HTML / timeout / non-HTML / 404 / exception) MUST return None or a
LinkPeek and MUST emit a log line — silent None is a bug.
"""

import logging

import httpx
import pytest
import respx

from showrunner.link_peek import LinkPeek, peek_link


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_happy_path_html() -> None:
    body = (
        "<html><head><title>Example Title</title>"
        "<meta name='description' content='Demo of the thing.'>"
        "</head><body><p>Hello world</p></body></html>"
    )
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=body)
    )
    peek = await peek_link("https://example.com/")
    assert isinstance(peek, LinkPeek)
    assert peek.title == "Example Title"
    assert "Demo of the thing." in peek.summary
    assert peek.final_url.startswith("https://example.com/")


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_non_html_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://api.example.com/data.json").mock(
        return_value=httpx.Response(200, headers={"content-type": "application/json"}, text="{}")
    )
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://api.example.com/data.json")
    assert peek is None
    assert any("link_peek_failed" in r.message and "non_html" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_http_error_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://example.com/404").mock(return_value=httpx.Response(404))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://example.com/404")
    assert peek is None
    assert any("link_peek_failed" in r.message and "http_error" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_timeout_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://slow.example.com/").mock(side_effect=httpx.TimeoutException("slow"))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://slow.example.com/", timeout_sec=0.05)
    assert peek is None
    assert any("link_peek_failed" in r.message and "timeout" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_exception_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://bad.example.com/").mock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://bad.example.com/")
    assert peek is None
    assert any("link_peek_failed" in r.message and "exception" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_truncates_to_max_bytes() -> None:
    huge = "<html><head><title>T</title></head><body>" + ("a" * 200_000) + "</body></html>"
    respx.get("https://big.example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=huge)
    )
    peek = await peek_link("https://big.example.com/", max_bytes=2048)
    assert peek is not None
    # Summary truncated to ≤400 chars regardless of body size.
    assert len(peek.summary) <= 400


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_logs_start_and_done(caplog: pytest.LogCaptureFixture) -> None:
    body = "<html><head><title>Ok</title></head><body><p>x</p></body></html>"
    respx.get("https://ok.example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=body)
    )
    with caplog.at_level(logging.INFO):
        await peek_link("https://ok.example.com/")
    msgs = [r.message for r in caplog.records]
    assert any("link_peek_start" in m for m in msgs)
    assert any("link_peek_done" in m for m in msgs)
