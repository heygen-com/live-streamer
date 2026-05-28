"""Plan §7+§8 Task 2: _safe_trending_map parses github.com/trending DOM.

We mock playwright's `Page.evaluate` to return a fixture list shaped like
what the JS scraper produces. This keeps the test deterministic and fast;
the LIVE Playwright check lives in tests/live/test_trending_parse_live.py.
"""

import pytest

from showrunner.browser_scout import _safe_trending_map, ScoutLimits


class _FakePage:
    """Minimal page double matching the surface _safe_trending_map uses."""

    def __init__(self, url: str, evaluate_return):
        self._url = url
        self._evaluate_return = evaluate_return

    @property
    def url(self) -> str:
        return self._url

    async def evaluate(self, _script, *_args):
        return self._evaluate_return


_FIXTURE_ENTRIES = [
    {
        "repo_slug": "kuzu-db/kuzu",
        "repo_url": "https://github.com/kuzu-db/kuzu",
        "headline_text": "kuzu-db / kuzu",
        "description": "Embeddable property graph database",
        "rank": 1,
        "language": "C++",
    },
    {
        "repo_slug": "astral-sh/ruff",
        "repo_url": "https://github.com/astral-sh/ruff",
        "headline_text": "astral-sh / ruff",
        "description": "An extremely fast Python linter",
        "rank": 2,
        "language": "Rust",
    },
]


@pytest.mark.asyncio
async def test_safe_trending_map_returns_none_off_trending() -> None:
    page = _FakePage(url="https://github.com/owner/repo", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is None


@pytest.mark.asyncio
async def test_safe_trending_map_parses_today() -> None:
    page = _FakePage(url="https://github.com/trending", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.period == "today"
    assert [e.repo_slug for e in out.entries] == ["kuzu-db/kuzu", "astral-sh/ruff"]
    # Selector must be the stable href-ends-with form used by visible-link rewrite.
    assert out.entries[0].selector == 'css=a[href$="/kuzu-db/kuzu"]'
    # repo_url is absolute even though page hrefs are relative.
    assert out.entries[1].repo_url == "https://github.com/astral-sh/ruff"


@pytest.mark.asyncio
async def test_safe_trending_map_picks_period_from_query() -> None:
    page = _FakePage(url="https://github.com/trending?since=weekly", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.period == "weekly"


@pytest.mark.asyncio
async def test_safe_trending_map_evaluate_raises_returns_none() -> None:
    class _BrokenPage(_FakePage):
        async def evaluate(self, _script, *_args):  # noqa: ARG002
            raise RuntimeError("DOM gone")

    page = _BrokenPage(url="https://github.com/trending", evaluate_return=None)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is None  # never raises; falls back to None


@pytest.mark.asyncio
async def test_safe_trending_map_empty_returns_empty_map_not_none() -> None:
    page = _FakePage(url="https://github.com/trending", evaluate_return=[])
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.entries == ()
    assert out.period == "today"
