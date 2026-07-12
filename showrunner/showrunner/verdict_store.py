"""Durable verdict store backing the leaderboard overlay (Plan 7).

The episode loop calls `VerdictStore.record(...)` when an episode's finale
scene is served (lifecycle = aired, not push-time; a cut-short episode is
NOT recorded). The orchestrator's `_read_leaderboard_overlay` reads the
same `repo_scores` table READ-ONLY and exposes it to OBS via
`/overlay/leaderboard_data`.

This module is intentionally separate from:
- `ShowLedger` (Plan 6 — in-memory cross-episode anti-repeat memory)
- `RepoRoastState` (per-repo scoreboard inside one roast)
- `EventLog` (durable event timeline; different schema, different consumer)

The `repo_scores` schema is PINNED by the leaderboard reader:
   SELECT repo, score, submitter FROM repo_scores
   WHERE id IN (SELECT MAX(id) FROM repo_scores GROUP BY repo)
   ORDER BY score {ASC|DESC}, id DESC LIMIT ?

So the writer MUST provide those four columns (`id` auto-increments,
`repo`, `score`, `submitter`). The extra columns (`verdict_line`,
`episode_id`, `ruled_at`, `tags_json`, `session_id`) are audit metadata —
the reader doesn't use them today but they're useful for postmortem,
future leaderboard variants, and tagging cross-references.

Design discipline:
- **Best-effort + fail-safe**: ANY DB error logs and returns False.
  The show must never crash because the leaderboard couldn't be
  written. Persistence is a side-effect, not a load-bearing dependency.
- **Append-only**: we never UPDATE or DELETE. A re-roast inserts a new
  row; the reader takes MAX(id) per repo (so the latest verdict wins
  for leaderboard ranking, while the prior verdict remains in the audit
  trail).
- **Idempotent open/close**: the runner may call open() and close()
  more than once across lifecycle events.
- **Score clamped 0-100**: the LLM occasionally hallucinates a 250
  or negative; clamping protects the leaderboard ordering.
- **Empty repo rejected**: a bad URL path can leave the loop with
  `_episode_repo_url=""`; refuse rather than insert a meaningless row.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS repo_scores (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT NOT NULL,
    score        INTEGER NOT NULL,
    verdict_line TEXT,
    submitter    TEXT,
    episode_id   TEXT,
    ruled_at     TEXT NOT NULL,
    tags_json    TEXT,
    session_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_repo_scores_repo ON repo_scores(repo);
CREATE INDEX IF NOT EXISTS idx_repo_scores_score ON repo_scores(score);

-- Durable dedup ledger (2026-06-01). A repo enters here the moment its verdict
-- is AUTHORED (score known), decoupled from audio-complete — so a roasted repo
-- whose playback is interrupted before the verdict finishes speaking is still
-- recorded and never re-roasted. `repo_scores` remains the SPOKEN leaderboard
-- (written at audio-complete, read by the OBS overlays unchanged); this table
-- is the "we already roasted it" truth that survives a mid-episode kill.
CREATE TABLE IF NOT EXISTS roasted_repos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT NOT NULL,
    score        INTEGER,
    verdict_line TEXT,
    submitter    TEXT,
    episode_id   TEXT,
    recorded_at  TEXT NOT NULL,
    session_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_roasted_repos_repo ON roasted_repos(repo);
"""


class VerdictStore:
    """Append-only writer for the `repo_scores` table.

    Construction is cheap and doesn't touch the disk. Call `open()` once
    before the first `record(...)` (or just call `record(...)` directly;
    it auto-opens). The runner is expected to `close()` in its `finally:`
    block.

    The optional `session_id` is stamped on every row recorded by this
    instance — set it to the show-start identifier so verdicts can be
    grouped by run/session in postmortem queries.
    """

    def __init__(self, db_path: str | Path, *, session_id: str | None = None):
        self._db_path = Path(db_path)
        self._session_id = session_id
        self._conn: sqlite3.Connection | None = None

    def set_session_id(self, session_id: str | None) -> None:
        """Update the id stamped on subsequent rows. The loop calls this with
        the live HeyGen session id (= M1 stream_id = Temporal workflow_id) as
        it observes M1's runtime status — sessions rotate every ~50 min, so a
        constructor-time value goes stale (and in practice was never passed:
        11,494 rows with session_id NULL as of 2026-07-11)."""
        self._session_id = session_id

    def open(self) -> None:
        """Create the parent directory if needed, open the DB in WAL mode,
        and ensure the schema exists. Idempotent — a second open() is a
        no-op."""
        if self._conn is not None:
            return
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path))
            # WAL keeps the reader (in stream_orchestrator) lock-free
            # while we write. synchronous=NORMAL is the standard
            # trade-off: durability is per-checkpoint, not per-commit,
            # which is fine for a leaderboard.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            conn.commit()
            self._conn = conn
        except sqlite3.Error as e:
            # open() shouldn't normally fail; if it does we still want
            # to keep the show running. The caller's next record() call
            # will retry open() automatically.
            logger.warning("verdict_store.open_failed error=%s", str(e)[:160])
            self._conn = None

    def close(self) -> None:
        """Close the underlying connection. Idempotent."""
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error as e:
                logger.warning("verdict_store.close_failed error=%s", str(e)[:160])
            self._conn = None

    def record(
        self,
        *,
        repo: str,
        score: int,
        verdict_line: str = "",
        submitter: str | None = None,
        episode_id: str | None = None,
        tags: dict | None = None,
    ) -> bool:
        """Append one verdict row. Returns True on success, False on any
        error (logged at WARNING). Never raises — persistence must not
        crash the show.

        Validation:
        - `repo` is stripped and required (empty → False)
        - `score` is coerced to int and clamped to 0-100 (None/string → False)
        - everything else is best-effort

        The `ruled_at` timestamp is stamped here (UTC, ISO 8601) — the
        caller doesn't supply it.
        """
        # Auto-open if the caller skipped it (keeps the loop's call site
        # simple — no need to remember to open before the first record).
        if self._conn is None:
            self.open()
            if self._conn is None:
                # open() failed and already logged. Just refuse this write.
                return False

        # Required field: repo (after stripping).
        repo = (repo or "").strip()
        if not repo:
            return False

        # Required field: score (coerce to int, clamp to 0-100).
        try:
            score_i = max(0, min(100, int(score)))
        except (TypeError, ValueError):
            return False

        try:
            self._conn.execute(
                "INSERT INTO repo_scores ("
                "repo, score, verdict_line, submitter, episode_id, "
                "ruled_at, tags_json, session_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo,
                    score_i,
                    verdict_line or "",
                    submitter,
                    episode_id,
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(tags) if tags else None,
                    self._session_id,
                ),
            )
            self._conn.commit()
            return True
        except sqlite3.Error as e:
            logger.warning(
                "verdict_store.record_failed repo=%s score=%s error=%s",
                repo, score_i, str(e)[:160],
            )
            return False

    def mark_roasted(
        self,
        *,
        repo: str,
        score: int | None = None,
        verdict_line: str = "",
        submitter: str | None = None,
        episode_id: str | None = None,
    ) -> bool:
        """Record that `repo` has been roasted, into the durable dedup ledger
        (`roasted_repos`), the moment its verdict is AUTHORED — BEFORE the
        verdict audio finishes (or even starts). This is what survives a kill:
        if playback is interrupted, the repo is still in the dedup set and won't
        be re-roasted. The SPOKEN leaderboard row (`repo_scores`) is still
        written separately at audio-complete via `record(...)`.

        Append-only + idempotent at the read layer (dedup reads DISTINCT repo).
        Never raises — persistence must not crash the show."""
        if self._conn is None:
            self.open()
            if self._conn is None:
                return False
        repo = (repo or "").strip()
        if not repo:
            return False
        score_i: int | None
        try:
            score_i = max(0, min(100, int(score))) if score is not None else None
        except (TypeError, ValueError):
            score_i = None
        try:
            self._conn.execute(
                "INSERT INTO roasted_repos ("
                "repo, score, verdict_line, submitter, episode_id, recorded_at, session_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    repo,
                    score_i,
                    verdict_line or "",
                    submitter,
                    episode_id,
                    datetime.now(timezone.utc).isoformat(),
                    self._session_id,
                ),
            )
            self._conn.commit()
            return True
        except sqlite3.Error as e:
            logger.warning(
                "verdict_store.mark_roasted_failed repo=%s error=%s", repo, str(e)[:160],
            )
            return False

    def recent_summaries(self, *, n: int = 6) -> list:
        """Plan 8: read the N most-recent verdicts as EpisodeSummary objects,
        newest first. Used by the runner at boot to hydrate ShowLedger
        across process restarts.

        Takes MAX(id) per repo so a re-roast supersedes the older row
        (matches the leaderboard reader's semantics — the anti-repeat key
        is the repo, not the individual roast). `beats` is left empty:
        the verdict_store doesn't persist beats, and beat detail is only
        useful for SAME-session anti-repeat (full beats still record via
        the runtime path).

        Best-effort: any sqlite3.Error returns an empty list and logs at
        WARNING. The show MUST boot even when verdicts.sqlite is missing,
        corrupted, or schema-drifted.
        """
        from .show_ledger import EpisodeSummary

        try:
            n = max(0, int(n))
        except (TypeError, ValueError):
            return []
        if n == 0:
            return []
        if self._conn is None:
            self.open()
            if self._conn is None:
                return []

        try:
            rows = self._conn.execute(
                "SELECT repo, score, COALESCE(verdict_line, ''), submitter "
                "FROM repo_scores "
                "WHERE id IN (SELECT MAX(id) FROM repo_scores GROUP BY repo) "
                "ORDER BY id DESC "
                "LIMIT ?",
                (n,),
            ).fetchall()
        except sqlite3.Error as e:
            logger.warning(
                "verdict_store.recent_summaries_failed n=%s error=%s",
                n, str(e)[:160],
            )
            return []

        summaries: list = []
        for repo, score, verdict_line, submitter in rows:
            if not repo:
                continue
            try:
                clamped = max(0, min(100, int(score)))
            except (TypeError, ValueError):
                continue
            summaries.append(
                EpisodeSummary(
                    repo=repo,
                    score=clamped,
                    verdict_line=verdict_line or "",
                    beats=(),
                    submitter=submitter,
                )
            )
        return summaries

    def latest_summary(self, repo_slug: str):
        """The most-recent verdict for ONE repo slug (case-insensitive) as an
        EpisodeSummary, or None. Used by the chat callback path to recall the
        ACTUAL prior verdict when a viewer submits an already-roasted repo —
        the durable store, not the capped prompt-memory ledger, is the source.

        Best-effort + fail-safe: any error / missing row returns None."""
        from .show_ledger import EpisodeSummary

        slug = (repo_slug or "").strip()
        if not slug:
            return None
        if self._conn is None:
            self.open()
            if self._conn is None:
                return None
        try:
            row = self._conn.execute(
                "SELECT repo, score, COALESCE(verdict_line, ''), submitter "
                "FROM repo_scores WHERE LOWER(repo) = LOWER(?) "
                "ORDER BY id DESC LIMIT 1",
                (slug,),
            ).fetchone()
            if not row:
                # Fall back to the durable dedup ledger: a repo roasted but
                # interrupted before audio-complete has no repo_scores row yet,
                # but a viewer re-submitting it should still recall the verdict.
                row = self._conn.execute(
                    "SELECT repo, COALESCE(score, 0), COALESCE(verdict_line, ''), submitter "
                    "FROM roasted_repos WHERE LOWER(repo) = LOWER(?) "
                    "ORDER BY id DESC LIMIT 1",
                    (slug,),
                ).fetchone()
        except sqlite3.Error as e:
            logger.warning(
                "verdict_store.latest_summary_failed slug=%s error=%s",
                slug, str(e)[:160],
            )
            return None
        if not row:
            return None
        repo, score, verdict_line, submitter = row
        try:
            clamped = max(0, min(100, int(score)))
        except (TypeError, ValueError):
            return None
        return EpisodeSummary(
            repo=repo, score=clamped, verdict_line=verdict_line or "",
            beats=(), submitter=submitter,
        )

    def all_roasted_slugs(self, *, within_hours: float | None = None) -> frozenset[str]:
        """Return the set of repo slugs roasted within the last `within_hours`
        (durable). `within_hours=None` ⇒ all-time (every distinct repo ever
        roasted) — the legacy behavior.

        This is the source-exhaustion memory: unlike `ShowLedger`
        (prompt-memory, capped at the most-recent few) this reads EVERY
        distinct `repo` in the table, so trending / slop selection can avoid
        re-roasting anything seen on a prior run or earlier in this run.

        The TTL (`within_hours`) lets trending AND the slop source recycle a
        repo after the window elapses, so a long run never PERMANENTLY exhausts
        — the show keeps finding fuel by re-allowing repos last roasted more
        than N hours ago. Both timestamp columns (`repo_scores.ruled_at`,
        `roasted_repos.recorded_at`) are written with the SAME UTC ISO-8601
        format, so a lexical `>=` against an ISO cutoff is a correct
        chronological comparison.

        Slugs are returned lowercased so callers can compare against
        trending / slop slugs without worrying about case drift (GitHub treats
        owner/name case-insensitively for routing). Repos are stored as
        full slugs (e.g. `astral-sh/ruff`); a stored value that doesn't
        look like a slug is still returned verbatim-lowercased — the
        caller's membership test simply won't match a candidate entry.

        Best-effort + fail-safe: any sqlite3.Error returns an EMPTY
        frozenset and logs at WARNING. An empty set means "exclude
        nothing", which is the safe degradation (we'd rather risk a
        repeat than crash the source ladder).
        """
        if self._conn is None:
            self.open()
            if self._conn is None:
                return frozenset()
        try:
            # Union the SPOKEN leaderboard (repo_scores) with the durable dedup
            # ledger (roasted_repos) so a repo roasted-but-interrupted (verdict
            # authored, playback killed before audio-complete) is still excluded
            # from re-selection.
            if within_hours is None:
                rows = self._conn.execute(
                    "SELECT DISTINCT repo FROM repo_scores "
                    "UNION SELECT DISTINCT repo FROM roasted_repos"
                ).fetchall()
            else:
                try:
                    hrs = max(0.0, float(within_hours))
                except (TypeError, ValueError):
                    hrs = 0.0
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=hrs)).isoformat()
                rows = self._conn.execute(
                    "SELECT DISTINCT repo FROM repo_scores WHERE ruled_at >= ? "
                    "UNION SELECT DISTINCT repo FROM roasted_repos WHERE recorded_at >= ?",
                    (cutoff, cutoff),
                ).fetchall()
        except sqlite3.Error as e:
            logger.warning("verdict_store.all_roasted_slugs_failed error=%s", str(e)[:160])
            return frozenset()
        slugs: set[str] = set()
        for (repo,) in rows:
            if not repo:
                continue
            slug = str(repo).strip().lower()
            if slug:
                slugs.add(slug)
        return frozenset(slugs)
