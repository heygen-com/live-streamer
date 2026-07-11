"""Plan 7 Task 1 — VerdictStore writer contract tests.

Pins:
- the `repo_scores` schema is created on `open()` (idempotent)
- `record(...)` inserts a row and returns True
- score is clamped to 0-100 (LLM occasionally emits out-of-range)
- empty/whitespace repo is rejected (returns False, no row inserted)
- the writer's schema satisfies the leaderboard reader's query
  (a re-roast supersedes the old score via MAX(id))
- DB errors return False instead of raising (the show must never crash
  because the leaderboard couldn't be written)
"""

from __future__ import annotations

import sqlite3

from showrunner.verdict_store import VerdictStore


# The leaderboard reader's exact query (stream_orchestrator's
# `_read_leaderboard_overlay` in http_server.py). Pinned here so the
# writer's schema is proven to satisfy the reader contract without a
# cross-package import.
_READER_TOP = (
    "SELECT repo, score, submitter FROM repo_scores "
    "WHERE id IN (SELECT MAX(id) FROM repo_scores GROUP BY repo) "
    "ORDER BY score DESC, id DESC LIMIT ?"
)


def test_open_creates_table_and_record_inserts(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(
        repo="foo/bar", score=42, verdict_line="Mid.", submitter="alex",
    ) is True
    store.close()

    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute(
        "SELECT repo, score, verdict_line, submitter FROM repo_scores"
    ).fetchall()
    conn.close()
    assert rows == [("foo/bar", 42, "Mid.", "alex")]


def test_record_clamps_score_above_100(tmp_path) -> None:
    """LLM occasionally hallucinates a 250 or other out-of-range integer —
    clamp to 0-100 so the leaderboard ordering stays sane."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(repo="a/b", score=250) is True
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    score = conn.execute("SELECT score FROM repo_scores").fetchone()[0]
    conn.close()
    assert score == 100


def test_record_clamps_score_below_zero(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(repo="c/d", score=-7) is True
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    score = conn.execute("SELECT score FROM repo_scores").fetchone()[0]
    conn.close()
    assert score == 0


def test_record_rejects_empty_repo(tmp_path) -> None:
    """A bad URL path can leave `_episode_repo_url=''`; refuse rather than
    insert a meaningless row."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(repo="   ", score=50) is False
    assert store.record(repo="", score=50) is False
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT COUNT(*) FROM repo_scores").fetchone()[0]
    conn.close()
    assert rows == 0


def test_record_rejects_non_integer_score(tmp_path) -> None:
    """Score must be coercible to int. None / strings / floats that aren't
    numeric all fall back to refusing the write."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(repo="a/b", score=None) is False  # type: ignore[arg-type]
    assert store.record(repo="a/b", score="not a number") is False  # type: ignore[arg-type]
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT COUNT(*) FROM repo_scores").fetchone()[0]
    conn.close()
    assert rows == 0


def test_record_satisfies_reader_query_with_max_id_supersede(tmp_path) -> None:
    """The reader takes MAX(id) per repo (so a re-roast supersedes the old
    score) and orders by score. Prove the writer's schema serves that
    query end-to-end."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/low", score=12, submitter="kev")
    store.record(repo="b/high", score=88, submitter=None)
    store.record(repo="a/low", score=40, submitter="kev")  # supersedes 12
    store.close()

    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute(_READER_TOP, (5,)).fetchall()
    conn.close()
    # b/high (88) first; a/low shows 40 (the latest), not 12.
    assert rows[0] == ("b/high", 88, None)
    alow = next(r for r in rows if r[0] == "a/low")
    assert alow[1] == 40


def test_record_records_optional_metadata(tmp_path) -> None:
    """verdict_line + episode_id + tags are all stored when supplied —
    the reader doesn't read them today but they're useful for audit /
    future leaderboard tooling."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.record(
        repo="audited/repo",
        score=55,
        verdict_line="Mid-tier with a fixable demo.",
        submitter="kev",
        episode_id="ep-42",
        tags={"language": "Python", "stars": 1200},
    ) is True
    store.close()

    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    row = conn.execute(
        "SELECT verdict_line, episode_id, tags_json FROM repo_scores"
    ).fetchone()
    conn.close()
    assert row[0] == "Mid-tier with a fixable demo."
    assert row[1] == "ep-42"
    # tags_json is a JSON string — confirm round-trip.
    import json
    assert json.loads(row[2]) == {"language": "Python", "stars": 1200}


def test_record_threads_session_id_when_set(tmp_path) -> None:
    """session_id is set on the store at construction so EVERY recorded
    verdict carries the same show-session identifier (lets the
    leaderboard reader filter by session if the schema grows that way
    later)."""
    store = VerdictStore(
        str(tmp_path / "v.sqlite"), session_id="show-2026-05-28-001",
    )
    store.open()
    store.record(repo="x/y", score=33)
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    session_id = conn.execute("SELECT session_id FROM repo_scores").fetchone()[0]
    conn.close()
    assert session_id == "show-2026-05-28-001"


def test_record_ruled_at_is_iso8601_utc(tmp_path) -> None:
    """`ruled_at` is stamped automatically by the writer at INSERT time.
    Pin the format so downstream tooling (and the audit trail) can parse
    it consistently."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="x/y", score=33)
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    ruled_at = conn.execute("SELECT ruled_at FROM repo_scores").fetchone()[0]
    conn.close()
    # Tolerant of the +00:00 vs Z form; we just require a parseable
    # iso-8601 UTC string with a timezone offset.
    assert isinstance(ruled_at, str) and len(ruled_at) >= 19
    from datetime import datetime
    parsed = datetime.fromisoformat(ruled_at.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


def test_record_is_best_effort_after_close(tmp_path) -> None:
    """A write that errors must return False, not raise. Simulate a DB
    hiccup by closing the underlying connection mid-life and verify
    the writer logs + returns False instead of crashing the loop."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.close()
    # Force a broken connection state — the writer must catch the
    # sqlite3.ProgrammingError that comes from execute-on-closed.
    store._conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    store._conn.close()  # any execute() will raise from now on
    assert store.record(repo="x/y", score=10) is False


def test_open_is_idempotent(tmp_path) -> None:
    """Calling open() twice should be a no-op (not re-create the table or
    leak connections)."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    first_conn = store._conn
    store.open()  # second call
    assert store._conn is first_conn  # didn't recreate
    store.close()


def test_close_is_idempotent(tmp_path) -> None:
    """Calling close() twice is safe — the runner's finally block may
    invoke it after an exception that already closed it."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.close()
    store.close()  # should not raise
    assert store._conn is None


def test_record_auto_opens_if_not_yet_opened(tmp_path) -> None:
    """If the caller forgets to call open() first, record() should
    transparently open the DB. Keeps the loop's call site simple
    (no need to remember to open before the first record)."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    # Note: NO open() call.
    assert store.record(repo="auto/open", score=42) is True
    store.close()
    conn = sqlite3.connect(str(tmp_path / "v.sqlite"))
    rows = conn.execute("SELECT repo, score FROM repo_scores").fetchall()
    conn.close()
    assert rows == [("auto/open", 42)]


# ─── Plan 8: recent_summaries (cross-session hydrate read) ────────────


def test_recent_summaries_returns_empty_when_db_missing(tmp_path) -> None:
    """A fresh boot with no `verdicts.sqlite` yet must not crash hydrate.
    `open()` creates the schema; `recent_summaries` returns []."""
    store = VerdictStore(str(tmp_path / "absent.sqlite"))
    assert store.recent_summaries(n=6) == []
    store.close()


def test_recent_summaries_newest_first(tmp_path) -> None:
    """Plan 8 contract: hydrate input list MUST be newest-first so
    ShowLedger.hydrate_at_boot(...) preserves the order without flipping."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="oldest/a", score=10, verdict_line="A")
    store.record(repo="middle/b", score=50, verdict_line="B")
    store.record(repo="newest/c", score=90, verdict_line="C")
    summaries = store.recent_summaries(n=5)
    store.close()
    assert [s.repo for s in summaries] == ["newest/c", "middle/b", "oldest/a"]
    assert summaries[0].score == 90
    assert summaries[0].verdict_line == "C"


def test_recent_summaries_caps_at_n(tmp_path) -> None:
    """n caps the returned list. 12 verdicts in the store, n=6 ⇒ 6 rows."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    for i in range(12):
        store.record(repo=f"r/{i}", score=i * 5)
    summaries = store.recent_summaries(n=6)
    store.close()
    assert len(summaries) == 6


def test_recent_summaries_max_id_supersedes_re_roast(tmp_path) -> None:
    """A re-roast inserts a new row. The reader's MAX(id) per repo
    semantics mean only the LATEST roast appears in recent_summaries —
    matches the leaderboard reader and is exactly what anti-repeat needs."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/repo", score=20, verdict_line="first take")
    store.record(repo="a/repo", score=65, verdict_line="re-roast")  # supersedes
    store.record(repo="b/other", score=50, verdict_line="x")
    summaries = store.recent_summaries(n=5)
    store.close()
    # Only TWO rows (one per repo); a/repo shows the LATER score
    assert len(summaries) == 2
    a_repo = next(s for s in summaries if s.repo == "a/repo")
    assert a_repo.score == 65
    assert a_repo.verdict_line == "re-roast"


def test_recent_summaries_threads_submitter(tmp_path) -> None:
    """Chat-attributed verdicts must hydrate with submitter so the
    leaderboard's "@kev" attribution survives a restart."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="r/chat", score=70, submitter="kev")
    store.record(repo="r/auto", score=40, submitter=None)
    summaries = store.recent_summaries(n=5)
    store.close()
    by_repo = {s.repo: s for s in summaries}
    assert by_repo["r/chat"].submitter == "kev"
    assert by_repo["r/auto"].submitter is None


def test_recent_summaries_clamps_score_defensively(tmp_path) -> None:
    """A bug-inserted row with out-of-range score is clamped at read
    time so hydrate never produces a 250/100 ledger entry."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    # Bypass the writer's clamp by inserting directly.
    store._conn.execute(
        "INSERT INTO repo_scores (repo, score, ruled_at) VALUES (?, ?, ?)",
        ("bad/data", 250, "2026-01-01T00:00:00+00:00"),
    )
    store._conn.commit()
    summaries = store.recent_summaries(n=5)
    store.close()
    assert summaries[0].score == 100  # clamped


def test_recent_summaries_n_zero_returns_empty(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="r/a", score=10)
    assert store.recent_summaries(n=0) == []
    store.close()


def test_recent_summaries_after_close_reopens_or_returns_empty(tmp_path) -> None:
    """If the store was closed, recent_summaries auto-opens (mirrors
    record()'s auto-open behavior). A subsequent open failure returns []."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="r/a", score=10)
    store.close()
    # Calling recent_summaries after close — auto-opens
    summaries = store.recent_summaries(n=5)
    store.close()
    assert len(summaries) == 1
    assert summaries[0].repo == "r/a"


def test_all_roasted_slugs_returns_distinct_lowercased(tmp_path) -> None:
    """The durable source-exhaustion memory: every distinct repo ever
    roasted, lowercased, regardless of how many times or the order."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="astral-sh/ruff", score=82)
    store.record(repo="harry0703/MoneyPrinterTurbo", score=48)
    store.record(repo="astral-sh/ruff", score=70)  # re-roast: still one slug
    slugs = store.all_roasted_slugs()
    store.close()
    assert slugs == frozenset({"astral-sh/ruff", "harry0703/moneyprinterturbo"})


def test_all_roasted_slugs_empty_when_no_rows(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    assert store.all_roasted_slugs() == frozenset()
    store.close()


def test_all_roasted_slugs_auto_opens(tmp_path) -> None:
    """Mirrors record()/recent_summaries() auto-open behavior."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="r/a", score=10)
    store.close()
    slugs = store.all_roasted_slugs()
    store.close()
    assert slugs == frozenset({"r/a"})


def test_latest_summary_recalls_prior_verdict_case_insensitive(tmp_path) -> None:
    """Fix 3 (2026-05-31): latest_summary returns the most-recent verdict for a
    repo slug (case-insensitive), or None when unseen — the durable source for
    the chat callback line."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="codecrafters-io/build-your-own-x", score=40, verdict_line="old take")
    store.record(repo="codecrafters-io/build-your-own-x", score=52, verdict_line="The list earned it.")
    store.record(repo="other/repo", score=10)

    s = store.latest_summary("CodeCrafters-io/Build-Your-Own-X")  # different case
    assert s is not None
    assert s.score == 52                       # most-recent, not the older 40
    assert s.verdict_line == "The list earned it."
    assert store.latest_summary("never/seen") is None
    assert store.latest_summary("") is None
    store.close()


# ─── Durable dedup ledger (2026-06-01): roasted-but-interrupted survives ────

def test_mark_roasted_lands_row_in_db(tmp_path) -> None:
    """An episode whose verdict is AUTHORED writes a durable dedup row even if
    its audio never completes (no repo_scores row) — so it survives a kill."""
    db = str(tmp_path / "v.sqlite")
    store = VerdictStore(db)
    assert store.mark_roasted(
        repo="remotion-dev/remotion", score=71, verdict_line="Solid.", submitter=None,
    ) is True
    store.close()
    conn = sqlite3.connect(db)
    try:
        # NO repo_scores row (audio never completed)…
        assert conn.execute("SELECT COUNT(*) FROM repo_scores").fetchone()[0] == 0
        # …but a durable roasted_repos row exists in verdicts.sqlite.
        row = conn.execute(
            "SELECT repo, score FROM roasted_repos WHERE LOWER(repo)=LOWER(?)",
            ("remotion-dev/remotion",),
        ).fetchone()
        assert row == ("remotion-dev/remotion", 71)
    finally:
        conn.close()


def test_all_roasted_slugs_includes_dedup_only_repo(tmp_path) -> None:
    """A repo recorded ONLY in the dedup ledger (interrupted) is excluded from
    re-selection — all_roasted_slugs unions both tables."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.record(repo="a/spoken", score=50)                 # normal, audio-complete
    store.mark_roasted(repo="b/interrupted", score=33)       # killed mid-verdict
    slugs = store.all_roasted_slugs()
    assert "a/spoken" in slugs
    assert "b/interrupted" in slugs                          # the dedup-only repo


def test_latest_summary_falls_back_to_dedup_ledger(tmp_path) -> None:
    """A re-submitted interrupted repo still recalls its verdict from the dedup
    ledger when there's no spoken repo_scores row."""
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.mark_roasted(repo="c/only-dedup", score=12, verdict_line="Rough.")
    summ = store.latest_summary("c/only-dedup")
    assert summ is not None and summ.score == 12 and summ.verdict_line == "Rough."


def test_mark_roasted_rejects_empty_repo(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    assert store.mark_roasted(repo="   ", score=1) is False


def test_all_roasted_slugs_ttl_window_excludes_old_repos(tmp_path) -> None:
    """The TTL window (`within_hours`) re-allows a repo roasted longer ago than
    the window, so trending + the slop source recycle and the show never
    permanently exhausts. `within_hours=None` keeps the all-time behavior."""
    import sqlite3
    from datetime import datetime, timedelta, timezone

    db = str(tmp_path / "v.sqlite")
    store = VerdictStore(db)
    store.open()
    store.record(repo="recent/repo", score=40)
    store.mark_roasted(repo="old/repo", score=30)
    store.close()

    # Backdate old/repo's dedup-ledger timestamp to 40h ago.
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=40)).isoformat()
    conn = sqlite3.connect(db)
    conn.execute("UPDATE roasted_repos SET recorded_at = ? WHERE repo = ?", (old_ts, "old/repo"))
    conn.commit()
    conn.close()

    store2 = VerdictStore(db)
    store2.open()
    # All-time still sees both.
    assert store2.all_roasted_slugs() == frozenset({"recent/repo", "old/repo"})
    # 30h window excludes the 40h-old repo (recyclable) but keeps the recent one.
    assert store2.all_roasted_slugs(within_hours=30) == frozenset({"recent/repo"})
    store2.close()


def test_all_roasted_slugs_ttl_zero_hours_excludes_everything(tmp_path) -> None:
    store = VerdictStore(str(tmp_path / "v.sqlite"))
    store.open()
    store.record(repo="a/b", score=10)
    # within_hours=0 → cutoff is "now", so anything roasted before this instant
    # is outside the window (everything recyclable).
    assert store.all_roasted_slugs(within_hours=0) == frozenset()
    # None → all-time, still excluded.
    assert "a/b" in store.all_roasted_slugs(within_hours=None)
    store.close()
