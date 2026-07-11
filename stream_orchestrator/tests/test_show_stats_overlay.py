"""Tests for the /overlay/show_stats endpoint + `_read_show_stats` reader.

Discipline mirrors test_leaderboard_overlay.py:
1. The HTML file exists and references the data endpoint.
2. The reader is FAIL-SAFE for all error paths (missing file, no table,
   corrupt file, locked db) — the overlay must never 500 a live show.
3. The COUNTERS are correct against a seeded DB (roasts/repos/avg/today/
   highest/lowest/submitted/autonomous).

Schema pinned by HAND from showrunner.verdict_store._SCHEMA — same
compromise the leaderboard tests use (no shared schema module across
showrunner ↔ stream_orchestrator).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from stream_orchestrator.http_server import _read_show_stats


_SHOW_STATS_HTML = (
    Path(__file__).parent.parent / "stream_orchestrator" / "show_stats.html"
)


_SCHEMA = """
CREATE TABLE repo_scores (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  score INTEGER NOT NULL,
  verdict_line TEXT,
  submitter TEXT,
  episode_id TEXT,
  ruled_at TEXT NOT NULL,
  tags_json TEXT,
  session_id TEXT
);
"""


def _seed(db: Path, rows: list[tuple[str, int, str | None, str]]) -> None:
    """Rows in (repo, score, submitter, ruled_at) shape."""
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_SCHEMA)
        for repo, score, submitter, ruled_at in rows:
            conn.execute(
                "INSERT INTO repo_scores (repo, score, submitter, ruled_at) "
                "VALUES (?, ?, ?, ?)",
                (repo, score, submitter, ruled_at),
            )
        conn.commit()
    finally:
        conn.close()


# ─── HTML existence + endpoint wiring ──────────────────────────────────


def test_show_stats_html_exists_and_references_data_endpoint() -> None:
    """Sanity: the overlay HTML is shipped beside leaderboard.html and
    polls the matching data endpoint. Without this the /overlay/show_stats
    route would 404 at runtime even though the endpoint is wired."""
    assert _SHOW_STATS_HTML.is_file()
    text = _SHOW_STATS_HTML.read_text(encoding="utf-8")
    assert "/overlay/show_stats_data" in text
    # The poll-interval placeholder is replaced at request-time, like the
    # other overlays. If renamed the route handler would skip the replace
    # and the page would still load but poll at "NaN" ms.
    assert "{{POLL_MS}}" in text


# ─── reader fail-safety ────────────────────────────────────────────────


def test_missing_db_returns_zero_counters(tmp_path: Path) -> None:
    """First show, no verdicts yet: counters show zeros, not 500."""
    result = _read_show_stats(str(tmp_path / "nope.sqlite"))
    assert result["roasts"] == 0
    assert result["repos"] == 0
    assert result["avg_score"] == 0
    assert result["today"] == 0
    assert result["highest_score"] is None
    assert result["lowest_score"] is None
    assert result["submitted"] == 0
    assert result["autonomous"] == 0


def test_no_table_returns_zero_counters(tmp_path: Path) -> None:
    """DB file exists but writer crashed before creating the table."""
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(str(db)).close()
    result = _read_show_stats(str(db))
    assert result["roasts"] == 0
    assert result["highest_score"] is None


def test_corrupt_db_returns_zero_counters(tmp_path: Path) -> None:
    """Non-SQLite file at the DB path. Must not raise."""
    db = tmp_path / "corrupt.sqlite"
    db.write_bytes(b"definitely not sqlite")
    result = _read_show_stats(str(db))
    assert result["roasts"] == 0


def test_empty_table_returns_zero_counters(tmp_path: Path) -> None:
    """Table exists with the right schema but no rows yet."""
    db = tmp_path / "v.sqlite"
    sqlite3.connect(str(db)).executescript(_SCHEMA)
    result = _read_show_stats(str(db))
    assert result["roasts"] == 0
    assert result["repos"] == 0
    assert result["avg_score"] == 0
    assert result["highest_score"] is None
    assert result["lowest_score"] is None


# ─── counter correctness ───────────────────────────────────────────────


def test_counts_total_roasts_and_unique_repos(tmp_path: Path) -> None:
    """Two roasts on different repos → roasts=2, repos=2.
    Two roasts on the same repo (a re-roast) → roasts=2, repos=1."""
    db = tmp_path / "v.sqlite"
    _seed(db, [
        ("astral-sh/ruff", 82, None, "2026-05-27T10:00:00Z"),
        ("astral-sh/ruff", 78, "alex", "2026-05-28T10:00:00Z"),  # re-roast
        ("foo/bar", 40, None, "2026-05-28T10:00:00Z"),
    ])
    result = _read_show_stats(str(db))
    assert result["roasts"] == 3
    assert result["repos"] == 2


def test_avg_score_rounded(tmp_path: Path) -> None:
    """avg(82, 40) = 61. avg(82, 40, 22) = 48. Always returned as int."""
    db = tmp_path / "v.sqlite"
    _seed(db, [
        ("a/repo", 82, None, "2026-05-27T10:00:00Z"),
        ("b/repo", 40, None, "2026-05-27T10:00:00Z"),
    ])
    assert _read_show_stats(str(db))["avg_score"] == 61

    _seed_more(db, [("c/repo", 22, None, "2026-05-27T10:00:00Z")])
    assert _read_show_stats(str(db))["avg_score"] == 48


def test_highest_and_lowest_scores(tmp_path: Path) -> None:
    """highest_score=max, lowest_score=min across all verdicts."""
    db = tmp_path / "v.sqlite"
    _seed(db, [
        ("a/repo", 82, None, "2026-05-27T10:00:00Z"),
        ("b/repo", 22, None, "2026-05-27T10:00:00Z"),
        ("c/repo", 54, None, "2026-05-27T10:00:00Z"),
    ])
    result = _read_show_stats(str(db))
    assert result["highest_score"] == 82
    assert result["lowest_score"] == 22


def test_submitted_vs_autonomous_counts(tmp_path: Path) -> None:
    """Chat-picked vs host-picked rows split by submitter is null/empty.
    Useful for the operator to see how much of the show is community-driven."""
    db = tmp_path / "v.sqlite"
    _seed(db, [
        ("a/repo", 82, None, "2026-05-27T10:00:00Z"),       # autonomous
        ("b/repo", 40, "alex", "2026-05-27T10:00:00Z"),     # chat
        ("c/repo", 54, "bob", "2026-05-27T10:00:00Z"),      # chat
        ("d/repo", 30, "", "2026-05-27T10:00:00Z"),         # empty string → autonomous
    ])
    result = _read_show_stats(str(db))
    assert result["submitted"] == 2
    assert result["autonomous"] == 2


def test_today_counter_uses_utc_date(tmp_path: Path) -> None:
    """`today` counts only rows whose ruled_at falls on the current UTC
    date. Rows from yesterday don't bump today's counter."""
    db = tmp_path / "v.sqlite"
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _seed(db, [
        ("today/one", 60, None, f"{today_utc}T03:00:00Z"),
        ("today/two", 70, None, f"{today_utc}T22:00:00Z"),
        ("yesterday/one", 30, None, "2025-12-31T22:00:00Z"),
    ])
    result = _read_show_stats(str(db))
    assert result["today"] == 2
    assert result["roasts"] == 3


def _seed_more(db: Path, rows: list[tuple[str, int, str | None, str]]) -> None:
    """Append rows to an existing DB without re-running the schema."""
    conn = sqlite3.connect(str(db))
    try:
        for repo, score, submitter, ruled_at in rows:
            conn.execute(
                "INSERT INTO repo_scores (repo, score, submitter, ruled_at) "
                "VALUES (?, ?, ?, ?)",
                (repo, score, submitter, ruled_at),
            )
        conn.commit()
    finally:
        conn.close()
