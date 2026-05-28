"""Plan §7+§8 Task 3: capture_trending — single-navigation evidence for
the autonomous trending-browse transition.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.cues import BrowserCue
from showrunner.episode_capture import TrendingBundle, capture_trending
from showrunner.trending_map import TrendingEntry, TrendingMap


def _fake_snapshot(trending_map: TrendingMap) -> PageSnapshot:
    return PageSnapshot(
        url="https://github.com/trending",
        title="Trending repositories on GitHub today",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1000, "innerHeight": 800},
        visible_buttons=(),
        repo_map=None,
        trending_map=trending_map,
    )


@pytest.mark.asyncio
async def test_capture_trending_navigates_and_snapshots() -> None:
    tm = TrendingMap(
        entries=(
            TrendingEntry(
                repo_slug="a/one",
                repo_url="https://github.com/a/one",
                headline_text="a / one",
                description="x",
                selector='css=a[href$="/a/one"]',
                rank=1,
                language="Python",
            ),
        ),
        period="today",
    )
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(tm))

    bundle = await capture_trending(executor)

    assert isinstance(bundle, TrendingBundle)
    assert bundle.trending_url == "https://github.com/trending"
    assert bundle.map.entries == tm.entries
    # navigate cue fired exactly once, to /trending.
    executor.execute.assert_awaited_once()
    cue = executor.execute.await_args.args[0]
    assert isinstance(cue, BrowserCue)
    assert cue.op == "navigate"
    assert cue.target == "https://github.com/trending"


@pytest.mark.asyncio
async def test_capture_trending_returns_empty_map_when_snapshot_lacks_one() -> None:
    """A trending page that returned no entries (rare but possible — e.g.
    /trending mid-deploy) yields an empty TrendingMap, not a crash."""
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(TrendingMap(entries=(), period="today")))

    bundle = await capture_trending(executor)
    assert bundle.map.entries == ()
    assert bundle.map.period == "today"


# ─── link pre-fetch attachment (Task 5) ────────────────────────────────

from showrunner.episode_capture import CURIOSITY_KEYWORDS, OutlineEntry, capture_repo
from showrunner.link_peek import LinkPeek


def _outline_entry(order: int, text: str, *, kind: str = "link", section_id: str | None = None,
                   href: str = "https://example.com/") -> OutlineEntry:
    selector = f'css=a[href="{href}"]' if kind == "link" else f"text={text}"
    return OutlineEntry(
        order=order,
        kind=kind,
        text=text,
        selector=selector,
        section_id=section_id,
        y_offset=float(order * 100),
    )


@pytest.mark.asyncio
async def test_capture_repo_attaches_peek_to_curiosity_links(monkeypatch: pytest.MonkeyPatch) -> None:
    """A link whose text matches the curiosity heuristic gets a peek attached.
    Non-matching links don't get a peek (None remains)."""
    fake_outline = (
        _outline_entry(0, "homepage", href="https://example.com/home"),
        _outline_entry(1, "Read this article", href="https://example.com/blog"),  # not curiosity
        _outline_entry(2, "live demo", section_id="examples", href="https://example.com/demo"),
        _outline_entry(3, "Code block", kind="code"),  # NON-link kind → never peeked
    )

    monkeypatch.setattr(
        "showrunner.episode_capture._extract_page_outline",
        AsyncMock(return_value=fake_outline),
    )
    monkeypatch.setattr(
        "showrunner.episode_capture._extract_readme_text",
        AsyncMock(return_value="# Example\nReadme body."),
    )

    async def fake_peek(url, **_kwargs):
        return LinkPeek(title=f"T:{url}", summary=f"S:{url}", final_url=url)

    monkeypatch.setattr("showrunner.episode_capture.peek_link", fake_peek)

    from showrunner.browser_director import RepoMap, RepoAnchor

    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=RepoMap(
            owner="owner", name="repo",
            anchors=(RepoAnchor(id="readme-root", kind="readme_root", label="README", selector="css=#readme-root"),),
            file_tree=(), about=None, homepage_url=None,
            package_files=(), has_docs_folder=False, has_examples_folder=False,
            activity=None,
        ),
        trending_map=None,
    )

    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=snapshot)
    executor.page = MagicMock()  # used only by _extract_* which are stubbed

    bundle = await capture_repo(executor, "https://github.com/owner/repo")

    by_text = {e.text: e for e in bundle.outline}
    assert by_text["homepage"].peek is not None and by_text["homepage"].peek.title.startswith("T:")
    assert by_text["live demo"].peek is not None
    assert by_text["Read this article"].peek is None  # not curious
    assert by_text["Code block"].peek is None         # non-link kind


def test_curiosity_keywords_constant_exposed() -> None:
    """Document the exact heuristic so future authors can extend it safely."""
    assert "homepage" in CURIOSITY_KEYWORDS
    assert "demo" in CURIOSITY_KEYWORDS
    assert "playground" in CURIOSITY_KEYWORDS
    assert "live" in CURIOSITY_KEYWORDS


def test_curiosity_keywords_broadened_for_more_visit_links() -> None:
    """Operator preference 2026-05-28: visit_link should fire 1-2x per
    episode, not ≤1. The keyword set was broadened to peek docs / examples
    / tutorials / showcase pages — repos with a README that links to docs
    but no `demo` keyword would otherwise be visit-linkable but never
    peeked. Pin the new entries so a future trim doesn't silently regress
    the 1-2 visit_link target."""
    expected_new = {
        "docs", "documentation",
        "guide", "tutorial",
        "examples", "example", "showcase", "samples",
        "getting started", "quickstart", "quick start",
        "blog", "case study",
        "api reference", "reference",
    }
    missing = expected_new - CURIOSITY_KEYWORDS
    assert not missing, f"these new curiosity keywords are missing: {missing}"


def test_episode_max_peeks_per_bundle_is_at_least_8() -> None:
    """Operator preference 2026-05-28: bumped from 5 to 8 to give the
    author more visit_link candidates. If a future tweak drops it below
    8, the broadened CURIOSITY_KEYWORDS lose half their value (only the
    first 5 in document order would actually get pre-fetched)."""
    from showrunner.episode_capture import EPISODE_MAX_PEEKS_PER_BUNDLE
    assert EPISODE_MAX_PEEKS_PER_BUNDLE >= 8
