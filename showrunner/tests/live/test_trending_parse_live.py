"""Live: navigate a real headless Chromium to github.com/trending and
assert _safe_trending_map returns ≥10 valid entries. Catches the day
GitHub redesigns the trending page.

Run: cd showrunner && uv run pytest -m live -q tests/live/test_trending_parse_live.py
"""

import pytest

pytestmark = pytest.mark.live


@pytest.mark.asyncio
async def test_real_trending_yields_ten_plus_entries() -> None:
    pytest.importorskip("playwright")
    from playwright.async_api import async_playwright

    from showrunner.browser_scout import _safe_trending_map, ScoutLimits

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto("https://github.com/trending", wait_until="domcontentloaded", timeout=10_000)
        tm = await _safe_trending_map(page, ScoutLimits())
        await browser.close()

    assert tm is not None, "trending_map must not be None on real /trending"
    assert len(tm.entries) >= 10, f"expected ≥10 entries, got {len(tm.entries)}"
    for e in tm.entries:
        assert "/" in e.repo_slug, f"bad slug: {e.repo_slug}"
        assert e.repo_url.startswith("https://github.com/"), e.repo_url
