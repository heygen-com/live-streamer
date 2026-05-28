"""Plan §7+§8 Task 1: TrendingEntry/TrendingMap contract and filters."""

from showrunner.show_ledger import EpisodeSummary, ShowLedger
from showrunner.trending_map import TrendingEntry, TrendingMap


def _entry(rank: int, slug: str, *, language: str | None = "Python", description: str = "x") -> TrendingEntry:
    return TrendingEntry(
        repo_slug=slug,
        repo_url=f"https://github.com/{slug}",
        headline_text=slug,
        description=description,
        selector=f'css=a[href$="/{slug}"]',
        rank=rank,
        language=language,
    )


def test_filter_against_drops_only_overlapping_slugs() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two"), _entry(3, "c/three")), period="today")
    filtered = tm.filter_against(frozenset({"b/two"}))
    assert [e.repo_slug for e in filtered.entries] == ["a/one", "c/three"]
    assert filtered.period == "today"


def test_filter_against_full_overlap_returns_empty_entries() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")
    filtered = tm.filter_against(frozenset({"a/one", "b/two"}))
    assert filtered.entries == ()


def test_filter_against_no_overlap_returns_same() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"),), period="today")
    filtered = tm.filter_against(frozenset({"x/none"}))
    assert filtered.entries == tm.entries


def test_filter_low_signal_drops_language_none_and_empty_description() -> None:
    tm = TrendingMap(
        entries=(
            _entry(1, "a/keep", language="Python", description="real description"),
            _entry(2, "b/no-lang", language=None, description="ok"),
            _entry(3, "c/empty-desc", language="Rust", description=""),
            _entry(4, "d/whitespace-desc", language="Go", description="   "),
        ),
        period="today",
    )
    filtered = tm.filter_low_signal()
    assert [e.repo_slug for e in filtered.entries] == ["a/keep"]


def test_filter_chain_preserves_period() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="weekly")
    chained = tm.filter_against(frozenset({"b/two"})).filter_low_signal()
    assert chained.period == "weekly"
    assert chained.entries == (_entry(1, "a/one"),)


def test_show_ledger_recent_slugs_empty() -> None:
    assert ShowLedger().recent_slugs() == frozenset()


def test_show_ledger_recent_slugs_defaults_to_max_history() -> None:
    ledger = ShowLedger(max_history=3)
    for i in range(5):
        ledger.record(EpisodeSummary(repo=f"r/{i}", score=i * 10, verdict_line="x"))
    # max_history=3 so only r/4, r/3, r/2 remain — default n=None means full window.
    assert ledger.recent_slugs() == frozenset({"r/4", "r/3", "r/2"})


def test_show_ledger_recent_slugs_caps_n() -> None:
    ledger = ShowLedger(max_history=6)
    for i in range(5):
        ledger.record(EpisodeSummary(repo=f"r/{i}", score=i, verdict_line="x"))
    assert ledger.recent_slugs(n=2) == frozenset({"r/4", "r/3"})
