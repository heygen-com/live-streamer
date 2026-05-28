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
