"""Plan 6 Task 1 tests: EpisodeSummary + ShowLedger contract.

Covers record/recent/render semantics, bounded history, anti-repeat
framing in the rendered memory block, and submitter/beat threading.
"""

from showrunner.show_ledger import EpisodeSummary, ShowLedger


def _summary(
    repo: str,
    score: int,
    line: str,
    beats=("claim", "verdict"),
    submitter=None,
) -> EpisodeSummary:
    return EpisodeSummary(
        repo=repo,
        score=score,
        verdict_line=line,
        beats=tuple(beats),
        submitter=submitter,
    )


def test_record_and_recent_newest_first() -> None:
    ledger = ShowLedger()
    ledger.record(_summary("a/one", 30, "Needs receipts."))
    ledger.record(_summary("b/two", 70, "Ship it."))
    recent = ledger.recent(5)
    assert [s.repo for s in recent] == ["b/two", "a/one"]


def test_history_is_bounded() -> None:
    ledger = ShowLedger(max_history=3)
    for i in range(6):
        ledger.record(_summary(f"r/{i}", i * 10, f"line {i}"))
    recent = ledger.recent(10)
    assert len(recent) == 3
    assert [s.repo for s in recent] == ["r/5", "r/4", "r/3"]


def test_recent_caps_n() -> None:
    ledger = ShowLedger()
    for i in range(5):
        ledger.record(_summary(f"r/{i}", i, "x"))
    assert len(ledger.recent(2)) == 2


def test_render_empty_is_empty_string() -> None:
    assert ShowLedger().render() == ""


def test_render_includes_repo_score_verdict_and_submitter() -> None:
    ledger = ShowLedger()
    ledger.record(
        _summary(
            "vercel/next.js",
            28,
            "Investor Theater.",
            beats=("claim", "install", "verdict"),
            submitter="alex",
        )
    )
    out = ledger.render()
    assert "vercel/next.js" in out
    assert "28" in out
    assert "Investor Theater." in out
    assert "alex" in out
    # The block is framed as an anti-repeat directive.
    assert "repeat" in out.lower() or "fresh" in out.lower()


def test_render_caps_to_n_most_recent() -> None:
    ledger = ShowLedger()
    for i in range(6):
        ledger.record(_summary(f"r/{i}", i, f"line {i}"))
    out = ledger.render(n=2)
    assert "r/5" in out and "r/4" in out
    assert "r/3" not in out


def test_render_house_pick_label_when_no_submitter() -> None:
    """A seed/scout episode (no chat submitter) is labeled 'house pick' so
    the next author call knows whether the prior repo came from a viewer."""
    ledger = ShowLedger()
    ledger.record(_summary("foo/bar", 22, "Meh.", submitter=None))
    out = ledger.render()
    assert "house pick" in out


def test_record_handles_empty_beats() -> None:
    """Some episodes finish with 0 grounded scenes (under_grounded). The
    summary still records cleanly without crashing the render."""
    ledger = ShowLedger()
    ledger.record(_summary("foo/bar", 10, "Dead repo.", beats=()))
    out = ledger.render()
    assert "foo/bar" in out
    # No empty brackets in the rendered line.
    assert "[]" not in out


# ─── Plan 8: cross-session hydrate ────────────────────────────────────


def test_hydrate_at_boot_empty_is_noop() -> None:
    """Pre-Plan-8 behavior: an empty store ⇒ empty ledger, render is
    empty, recent_slugs is empty."""
    ledger = ShowLedger()
    loaded = ledger.hydrate_at_boot([])
    assert loaded == 0
    assert ledger.recent() == []
    assert ledger.render() == ""


def test_hydrate_at_boot_preserves_newest_first_order() -> None:
    """The input list is newest-first (matching VerdictStore.recent_summaries).
    After hydrate, ledger.recent() returns the SAME order."""
    ledger = ShowLedger()
    incoming = [
        _summary("newest/repo", 99, "A"),
        _summary("middle/repo", 50, "B"),
        _summary("oldest/repo", 1, "C"),
    ]
    loaded = ledger.hydrate_at_boot(incoming)
    assert loaded == 3
    out = ledger.recent(10)
    assert [s.repo for s in out] == ["newest/repo", "middle/repo", "oldest/repo"]


def test_hydrate_at_boot_is_idempotent() -> None:
    """Calling hydrate twice with the same input doesn't double-stack."""
    ledger = ShowLedger()
    items = [_summary(f"r/{i}", i, "x") for i in range(3)]
    ledger.hydrate_at_boot(items)
    ledger.hydrate_at_boot(items)  # second call clears + reloads
    out = ledger.recent(10)
    assert len(out) == 3
    assert [s.repo for s in out] == ["r/0", "r/1", "r/2"]


def test_hydrate_at_boot_caps_at_max_history() -> None:
    """A store with 12 rows shouldn't blow past the ledger's max_history."""
    ledger = ShowLedger(max_history=4)
    items = [_summary(f"r/{i}", i, "x") for i in range(12)]
    loaded = ledger.hydrate_at_boot(items)
    assert loaded == 4
    out = ledger.recent(10)
    assert len(out) == 4
    # The FIRST 4 of the input were kept (i.e., the newest 4).
    assert [s.repo for s in out] == ["r/0", "r/1", "r/2", "r/3"]


def test_hydrate_at_boot_then_record_stacks_normally() -> None:
    """After hydration, runtime record() still appends at the front and
    the bounded deque rolls off the oldest entries."""
    ledger = ShowLedger(max_history=3)
    ledger.hydrate_at_boot([_summary("old/a", 1, "A"), _summary("old/b", 2, "B")])
    ledger.record(_summary("new/c", 99, "C"))
    out = ledger.recent(10)
    assert [s.repo for s in out] == ["new/c", "old/a", "old/b"]


def test_hydrate_at_boot_populates_recent_slugs_for_trending_filter() -> None:
    """The whole point of Plan 8: trending preflight's duplicate filter
    sees hydrated entries immediately."""
    ledger = ShowLedger()
    ledger.hydrate_at_boot([
        _summary("astral-sh/ruff", 82, "x"),
        _summary("harry0703/MoneyPrinterTurbo", 38, "y"),
    ])
    slugs = ledger.recent_slugs()
    assert "astral-sh/ruff" in slugs
    assert "harry0703/MoneyPrinterTurbo" in slugs
