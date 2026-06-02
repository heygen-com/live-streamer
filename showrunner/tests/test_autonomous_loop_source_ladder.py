"""Source ladder + durable source-exhaustion (6-day unattended run).

Covers:
- Seed repo skipped (before any LLM) when already roasted.
- Durable all-roasted slugs (VerdictStore) filter the trending preflight.
- Today exhausted → falls through to weekly → monthly.
- Full exhaustion returns an empty map (no crash, no raw rank-1 repeat).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from showrunner.autonomous_loop import AutonomousLoop
from showrunner.episode_transitions import TransitionKind
from showrunner.trending_map import TrendingEntry, TrendingMap
from showrunner.verdict_store import VerdictStore


def _entry(rank: int, slug: str) -> TrendingEntry:
    return TrendingEntry(
        repo_slug=slug, repo_url=f"https://github.com/{slug}",
        headline_text=slug, description="desc",
        selector=f'css=a[href$="/{slug}"]', rank=rank, language="Python",
    )


def _ledger():
    return type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset(),
        "render": lambda self, n=4: "",
        "recent": lambda self, n=4: [],
    })()


def _selector_loop(*, seed_url: str, verdict_store: VerdictStore):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._chat_queue = None
    loop._show_ledger = _ledger()
    loop._verdict_store = verdict_store
    loop._callback_enabled = False
    loop._episode_seeded = False
    loop._autonomous_trending_on_empty = True
    loop._config = SimpleNamespace(episode_seed_url=seed_url)
    return loop


def test_seed_skipped_when_already_roasted(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="astral-sh/ruff", score=82)
    loop = _selector_loop(seed_url="https://github.com/astral-sh/ruff", verdict_store=store)

    source = loop._select_next_episode_source()

    # Already roasted → don't DIRECT_ACK the seed; fall through to trending.
    assert source is not None
    assert source.transition is TransitionKind.TRENDING_BROWSE
    assert loop._episode_seeded is True
    store.close()


class _ChatHead:
    def __init__(self, gid, url, user, ack_source="ok"):
        self.id = gid
        self.github_url = url
        self.twitch_user = user
        self.ack_source = ack_source


class _ChatQ:
    def __init__(self, heads):
        self._heads = heads

    def peek_at(self, offset):
        return self._heads[offset] if offset < len(self._heads) else None


def test_chat_duplicate_uses_durable_slugs_case_insensitive(tmp_path) -> None:
    """A chat-submitted repo already roasted (durably, possibly long ago and
    in different case) collapses to a callback instead of being re-roasted —
    using the durable VerdictStore set, not just the capped recent ledger."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="astral-sh/ruff", score=82)  # durable; NOT in recent ledger

    loop = AutonomousLoop.__new__(AutonomousLoop)
    # Chat row submits the SAME repo with different case.
    loop._chat_queue = _ChatQ([_ChatHead(1, "https://github.com/Astral-SH/Ruff", "alice")])
    loop._show_ledger = _ledger()  # recent_slugs empty — durable set must catch it
    loop._verdict_store = store
    loop._callback_enabled = True
    loop._episode_seeded = True
    loop._autonomous_trending_on_empty = True
    # chat_allow_repeat=False to exercise the collapse path (default is now True,
    # which re-roasts chat drops instead of collapsing).
    loop._config = SimpleNamespace(episode_seed_url="", chat_allow_repeat=False)

    source = loop._select_next_episode_source()
    store.close()

    # The duplicate collapsed: no DIRECT/GOOGLE ack to re-roast ruff; the
    # primary falls through to trending, and a callback scene was prepended.
    assert source is not None
    assert source.transition is TransitionKind.TRENDING_BROWSE
    assert source.transition_scenes  # callback scene present


def test_fresh_seed_is_used(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="other/repo", score=50)  # different repo
    loop = _selector_loop(seed_url="https://github.com/astral-sh/ruff", verdict_store=store)

    source = loop._select_next_episode_source()

    assert source is not None
    assert source.transition is TransitionKind.DIRECT_ACK
    assert source.url == "https://github.com/astral-sh/ruff"
    store.close()


def _preflight_loop(*, verdict_store: VerdictStore):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._show_ledger = _ledger()
    loop._verdict_store = verdict_store
    loop._preflight_executor = "exec"
    loop._trending_fetch_delay_sec = 0.0  # no inter-fetch sleep in tests
    loop._exhausted_rungs = {}
    import time as _t
    loop._clock = _t.monotonic
    return loop


def _patch_capture(monkeypatch, by_period: dict) -> dict:
    """Monkeypatch capture_trending to return a TrendingMap per period.
    Returns a dict tracking which periods were requested."""
    from showrunner.episode_capture import TrendingBundle
    from showrunner.browser_director import PageSnapshot

    seen = {"periods": []}

    async def fake_capture(executor, period="today", language=None):
        seen["periods"].append(period)
        tm = by_period.get(period, TrendingMap(entries=(), period=period))
        snap = PageSnapshot(
            url=f"https://github.com/trending?{period}", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=tm)

    monkeypatch.setattr("showrunner.autonomous_loop.capture_trending", fake_capture, raising=False)
    return seen


@pytest.mark.asyncio
async def test_durable_roasted_slugs_filter_trending(tmp_path, monkeypatch) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="astral-sh/ruff", score=82)  # all-time roasted
    loop = _preflight_loop(verdict_store=store)

    today = TrendingMap(entries=(_entry(1, "astral-sh/ruff"), _entry(2, "fresh/repo")), period="today")
    _patch_capture(monkeypatch, {"today": today})

    result = await loop._preflight_trending()
    # ruff is excluded by the DURABLE set even though the ledger is empty.
    assert [e.repo_slug for e in result.entries] == ["fresh/repo"]
    store.close()


@pytest.mark.asyncio
async def test_today_exhausted_falls_through_to_weekly(tmp_path, monkeypatch) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/seen", score=10)
    loop = _preflight_loop(verdict_store=store)

    by_period = {
        "today": TrendingMap(entries=(_entry(1, "a/seen"),), period="today"),  # fully roasted
        "weekly": TrendingMap(entries=(_entry(1, "weekly/fresh"),), period="weekly"),
    }
    seen = _patch_capture(monkeypatch, by_period)

    result = await loop._preflight_trending()
    assert [e.repo_slug for e in result.entries] == ["weekly/fresh"]
    assert result.period == "weekly"
    assert seen["periods"] == ["today", "weekly"]  # monthly not needed
    store.close()


@pytest.mark.asyncio
async def test_all_windows_exhausted_returns_empty_not_rank1(tmp_path, monkeypatch) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    for slug in ("a/seen", "b/seen", "c/seen"):
        store.record(repo=slug, score=10)
    loop = _preflight_loop(verdict_store=store)
    loop._trending_languages = ()  # focus on the default board's 3 windows

    by_period = {
        "today": TrendingMap(entries=(_entry(1, "a/seen"),), period="today"),
        "weekly": TrendingMap(entries=(_entry(1, "b/seen"),), period="weekly"),
        "monthly": TrendingMap(entries=(_entry(1, "c/seen"),), period="monthly"),
    }
    seen = _patch_capture(monkeypatch, by_period)

    result = await loop._preflight_trending()
    # No crash; empty entries; we did NOT fall back to an unfiltered rank-1.
    assert result.entries == ()
    assert seen["periods"] == ["today", "weekly", "monthly"]
    store.close()


def _patch_capture_by_rung(monkeypatch, by_rung: dict) -> dict:
    """Monkeypatch capture_trending keyed by (language, period). `by_rung` maps
    (language|None, period) -> TrendingMap; missing rungs return empty. Stamps
    each map's source_url from the (language, period) board URL so the browse
    target can be asserted. Records the ordered rungs requested."""
    from showrunner.episode_capture import TrendingBundle, _trending_board_url
    from showrunner.browser_director import PageSnapshot

    seen = {"rungs": []}

    async def fake_capture(executor, period="today", language=None):
        seen["rungs"].append((language, period))
        _norm, url = _trending_board_url(language, period)
        base = by_rung.get((language, period), TrendingMap(entries=(), period=period))
        tm = TrendingMap(entries=base.entries, period=base.period, source_url=url)
        snap = PageSnapshot(
            url=url, title="t", visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url=url, snapshot=snap, map=tm)

    monkeypatch.setattr("showrunner.autonomous_loop.capture_trending", fake_capture, raising=False)
    return seen


@pytest.mark.asyncio
async def test_ladder_falls_through_to_per_language_board(tmp_path, monkeypatch) -> None:
    """B: when the default board's three windows are exhausted, the ladder
    fetches per-language boards LAZILY and returns the first with fresh entries.
    Here every default rung is roasted; the `go` weekly board has a fresh repo."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    for slug in ("a/seen", "b/seen", "c/seen"):
        store.record(repo=slug, score=10)
    loop = _preflight_loop(verdict_store=store)
    loop._trending_languages = ("python", "go")  # small, deterministic set

    by_rung = {
        (None, "today"): TrendingMap(entries=(_entry(1, "a/seen"),), period="today"),
        (None, "weekly"): TrendingMap(entries=(_entry(1, "b/seen"),), period="weekly"),
        (None, "monthly"): TrendingMap(entries=(_entry(1, "c/seen"),), period="monthly"),
        # python boards exhausted too; go weekly has a fresh repo.
        ("go", "weekly"): TrendingMap(entries=(_entry(1, "go/fresh"),), period="weekly"),
    }
    seen = _patch_capture_by_rung(monkeypatch, by_rung)

    result = await loop._preflight_trending()

    assert [e.repo_slug for e in result.entries] == ["go/fresh"]
    # Walked the default board first, then python boards, reaching go:weekly —
    # and STOPPED there (lazy; never fetched go:monthly or beyond).
    assert seen["rungs"][:3] == [(None, "today"), (None, "weekly"), (None, "monthly")]
    assert seen["rungs"][-1] == ("go", "weekly")
    assert ("go", "monthly") not in seen["rungs"]
    # The chosen map carries the go weekly board URL — the browse must use it.
    assert result.source_url == "https://github.com/trending/go?since=weekly"
    store.close()


def test_browse_navigates_to_board_repo_came_from(tmp_path) -> None:
    """B critical: the browse/pick transition navigates to the EXACT board the
    chosen repo came from (the map's source_url), not a hardcoded /trending —
    or the pick's `href$="/owner/name"` click selector misses."""
    from showrunner.autonomous_loop import _browse_board_url
    from showrunner.trending_map import TrendingMap as _TM

    lang_board = _TM(entries=(), period="weekly",
                     source_url="https://github.com/trending/c%2B%2B?since=weekly")
    assert _browse_board_url(lang_board) == "https://github.com/trending/c%2B%2B?since=weekly"

    # Fallback: an older map with no source_url → period URL (not a crash).
    legacy = _TM(entries=(), period="monthly")
    assert _browse_board_url(legacy) == "https://github.com/trending?since=monthly"


@pytest.mark.asyncio
async def test_exhausted_rungs_skipped_within_ttl_then_rechecked(tmp_path, monkeypatch) -> None:
    """B follow-up: an all-roasted rung is cached and SKIPPED for the TTL (no
    re-fetch waste), then re-checked once the TTL expires."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/seen", score=10)
    loop = _preflight_loop(verdict_store=store)
    loop._trending_languages = ("python",)        # 3 default + 3 python = 6 rungs
    loop._trending_rung_ttl_sec = 100.0
    clock = {"t": 1000.0}
    loop._clock = lambda: clock["t"]
    seen = _patch_capture_by_rung(monkeypatch, {})  # every rung all-roasted/empty

    # 1) First preflight fetches all 6 rungs, marks each exhausted, returns empty.
    assert (await loop._preflight_trending()).entries == ()
    assert len(seen["rungs"]) == 6

    # 2) Within the TTL → every rung skipped; ZERO new fetches (the win).
    clock["t"] += 50.0
    assert (await loop._preflight_trending()).entries == ()
    assert len(seen["rungs"]) == 6

    # 3) After the TTL → rungs re-checked (GitHub may have rotated repos in).
    clock["t"] += 100.0  # 150s since the marks → past the 100s TTL
    await loop._preflight_trending()
    assert len(seen["rungs"]) == 12
    store.close()


@pytest.mark.asyncio
async def test_recheck_after_ttl_returns_now_fresh_rung(tmp_path, monkeypatch) -> None:
    """After the TTL the re-checked rung can return fresh repos that arrived."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/seen", score=10)
    loop = _preflight_loop(verdict_store=store)
    loop._trending_languages = ()  # default board only
    loop._trending_rung_ttl_sec = 100.0
    clock = {"t": 0.0}
    loop._clock = lambda: clock["t"]

    by_rung = {}  # all empty at first
    seen = _patch_capture_by_rung(monkeypatch, by_rung)
    assert (await loop._preflight_trending()).entries == ()   # exhausts today/weekly/monthly

    # A fresh repo lands on the daily board; before TTL it's still skipped...
    by_rung[(None, "today")] = TrendingMap(entries=(_entry(1, "now/fresh"),), period="today")
    clock["t"] = 50.0
    assert (await loop._preflight_trending()).entries == ()   # skipped — within TTL

    # ...after TTL the re-check finds it.
    clock["t"] = 150.0
    res = await loop._preflight_trending()
    assert [e.repo_slug for e in res.entries] == ["now/fresh"]
    store.close()


@pytest.mark.asyncio
async def test_inter_fetch_delay_between_board_fetches(tmp_path, monkeypatch) -> None:
    """A small delay separates actual board fetches so a deep-ladder preflight
    never bursts many navigations back-to-back (none before the first fetch)."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/seen", score=10)
    loop = _preflight_loop(verdict_store=store)
    loop._trending_languages = ("python",)   # 6 rungs, all all-roasted/empty
    loop._trending_fetch_delay_sec = 0.5
    loop._trending_rung_ttl_sec = 9999.0
    _patch_capture_by_rung(monkeypatch, {})

    sleeps: list[float] = []

    async def _fake_sleep(d):
        sleeps.append(d)

    monkeypatch.setattr("showrunner.autonomous_loop.asyncio.sleep", _fake_sleep)
    await loop._preflight_trending()

    assert sleeps == [0.5] * 5   # 6 fetches → 5 inter-fetch gaps, none before the first
    store.close()
