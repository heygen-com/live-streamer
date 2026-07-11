"""Live: peek_link against real static + SPA pages.

Run: cd showrunner && uv run pytest -m live -q tests/live/test_peek_link_live.py
"""

import pytest

from showrunner.link_peek import peek_link

pytestmark = pytest.mark.live


@pytest.mark.asyncio
async def test_peek_link_real_static_page_returns_title() -> None:
    peek = await peek_link("https://example.com/", timeout_sec=5.0)
    assert peek is not None, "example.com should return a parseable static page"
    assert peek.title != ""


@pytest.mark.asyncio
async def test_peek_link_real_404_returns_none() -> None:
    peek = await peek_link("https://example.com/this-should-be-404", timeout_sec=5.0)
    # example.com 404s land on a real 404 response.
    assert peek is None
