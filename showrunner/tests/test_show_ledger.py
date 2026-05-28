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
