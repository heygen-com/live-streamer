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


def test_curiosity_keywords_stays_focused_to_high_signal_set() -> None:
    """2026-05-28 PM: a brief expansion to 27 keywords (adding docs /
    tutorial / examples / showcase / etc.) was reverted after live
    measurement showed it pushed the LLM's first-scene latency past the
    60-second timeout on ~50% of runs. The keyword set is intentionally
    NARROW — only the highest-signal "go SEE the product" links. If you
    feel tempted to add 'docs' or 'tutorial', re-read the regression in
    CHANGELOG.md 2026-05-28 first.

    Pinned size: ≤15 entries. The 08:35 run that did 11 episodes back-
    to-back with zero LLM timeouts used exactly this set."""
    assert len(CURIOSITY_KEYWORDS) <= 15, (
        f"CURIOSITY_KEYWORDS has grown to {len(CURIOSITY_KEYWORDS)} entries — "
        "the broader heuristic adds peek summaries to the LLM payload and "
        "increases first-scene latency. Add ONLY after measuring a live "
        "regression that this fixes."
    )


def test_episode_max_peeks_per_bundle_is_5() -> None:
    """2026-05-28 PM: the cap was briefly bumped 5 → 8 to give the LLM
    more visit_link candidates. Live measurement: this added ~1,200
    chars per author payload and was the load-bearing change that
    pushed first-scene latency past the 60-second timeout. Reverted to
    the proven 5.

    If you change this, measure first_scene_sec across 10+ live runs
    BEFORE merging."""
    from showrunner.episode_capture import EPISODE_MAX_PEEKS_PER_BUNDLE
    assert EPISODE_MAX_PEEKS_PER_BUNDLE == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "period,expected_url",
    [
        ("today", "https://github.com/trending"),
        ("weekly", "https://github.com/trending?since=weekly"),
        ("monthly", "https://github.com/trending?since=monthly"),
    ],
)
async def test_capture_trending_navigates_to_period_url(period, expected_url) -> None:
    tm = TrendingMap(entries=(), period=period)
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(tm))

    bundle = await capture_trending(executor, period=period)

    assert bundle.trending_url == expected_url
    cue = executor.execute.await_args.args[0]
    assert cue.op == "navigate"
    assert cue.target == expected_url


@pytest.mark.asyncio
async def test_capture_trending_unknown_period_falls_back_to_today() -> None:
    tm = TrendingMap(entries=(), period="today")
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(tm))

    bundle = await capture_trending(executor, period="garbage")

    # Unknown period must not crash and must land on the default window.
    assert bundle.trending_url == "https://github.com/trending"
    cue = executor.execute.await_args.args[0]
    assert cue.target == "https://github.com/trending"


def test_trending_board_url_languages_aliases_and_encoding() -> None:
    """B: per-language board URLs — js/ts aliased to GitHub's slugs, `c++`
    URL-encoded, and the window appended via ?since= (today has none)."""
    from showrunner.episode_capture import _trending_board_url

    assert _trending_board_url(None, "today") == ("today", "https://github.com/trending")
    assert _trending_board_url(None, "weekly") == ("weekly", "https://github.com/trending?since=weekly")
    assert _trending_board_url("go", "today") == ("today", "https://github.com/trending/go")
    assert _trending_board_url("js", "weekly") == ("weekly", "https://github.com/trending/javascript?since=weekly")
    assert _trending_board_url("ts", "monthly") == ("monthly", "https://github.com/trending/typescript?since=monthly")
    assert _trending_board_url("c++", "today") == ("today", "https://github.com/trending/c%2B%2B")
    # Unknown window degrades to today (never crashes the ladder).
    assert _trending_board_url("rust", "bogus") == ("today", "https://github.com/trending/rust")


def test_trending_rungs_default_board_first_then_languages() -> None:
    """The default board's 3 windows lead; per-language rungs follow in order."""
    from showrunner.episode_capture import trending_rungs

    rungs = trending_rungs(("python", "go"))
    assert rungs[:3] == [(None, "today"), (None, "weekly"), (None, "monthly")]
    assert rungs[3:6] == [("python", "today"), ("python", "weekly"), ("python", "monthly")]
    assert rungs[6:9] == [("go", "today"), ("go", "weekly"), ("go", "monthly")]
    assert len(rungs) == 3 + 2 * 3


def test_trending_languages_from_env_override(monkeypatch) -> None:
    from showrunner.episode_capture import trending_languages_from_env, _DEFAULT_TRENDING_LANGUAGES
    monkeypatch.delenv("SHOWRUNNER_TRENDING_LANGUAGES", raising=False)
    assert trending_languages_from_env() == _DEFAULT_TRENDING_LANGUAGES
    monkeypatch.setenv("SHOWRUNNER_TRENDING_LANGUAGES", "python, go ,, rust")
    assert trending_languages_from_env() == ("python", "go", "rust")
