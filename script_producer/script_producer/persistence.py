"""SQLite-backed state for the script producer.

Six tables. The original four are from MODULE_2_ARCHITECTURE.md §10:
`script_queue`, `covered_repos`, `backlog`, `daily_log`. Phase 3 adds
`trending_cache` (GitHub /trending HTML scrape cache, 24h TTL) and
`patter_history` (content-hash dedup + reference audit trail for the
patter tier). See PHASE_3_DESIGN.md §5 and §7 respectively.

State machine (per architecture §6):
    queued → feeding → pending_seg_end → completed
                                      → abandoned

Phase 1 only transitions queued → feeding; the [SEG_END]-gated transitions
to completed/abandoned land in Phase 2 alongside validator + covered_repos
wiring.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


# State values — kept as module constants so a typo at a call site is a
# NameError, not a silent state-leak via string mismatch.
STATE_QUEUED = "queued"
STATE_FEEDING = "feeding"
STATE_PENDING_SEG_END = "pending_seg_end"
STATE_COMPLETED = "completed"
STATE_ABANDONED = "abandoned"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS script_queue (
    segment_id          TEXT PRIMARY KEY,
    repo_url            TEXT,
    tier                TEXT NOT NULL,
    script_text         TEXT NOT NULL,
    markers_json        TEXT NOT NULL,
    state               TEXT NOT NULL,
    generated_at        TEXT NOT NULL,
    queued_at           TEXT NOT NULL,
    fed_at              TEXT,
    completed_at        TEXT,
    abandoned_at        TEXT,
    validator_decision  TEXT NOT NULL DEFAULT 'approved'
);
CREATE INDEX IF NOT EXISTS idx_script_queue_state ON script_queue(state);
CREATE INDEX IF NOT EXISTS idx_script_queue_repo  ON script_queue(repo_url);

CREATE TABLE IF NOT EXISTS covered_repos (
    url                 TEXT PRIMARY KEY,
    last_segment_id     TEXT NOT NULL,
    summary             TEXT,
    sentiment           TEXT,
    reviewed_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backlog (
    url                 TEXT PRIMARY KEY,
    notes               TEXT,
    added_at            TEXT NOT NULL,
    last_considered_at  TEXT
);

CREATE TABLE IF NOT EXISTS daily_log (
    date                TEXT PRIMARY KEY,
    log_markdown        TEXT NOT NULL
);

-- Phase 3: trending_cache stores the parsed GitHub /trending HTML, refreshed
-- once per day. Lookup by `fetched_at`-bucket within the 24h TTL. AUTOINCREMENT
-- id (not owner_repo PK) lets us keep historical fetches; cleanup deletes
-- by `valid_until < now`. See PHASE_3_DESIGN.md §5.
CREATE TABLE IF NOT EXISTS trending_cache (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at          TEXT NOT NULL,
    valid_until         TEXT NOT NULL,
    owner_repo          TEXT NOT NULL,
    description         TEXT,
    language            TEXT,
    stars_today         INTEGER,
    stars_total         INTEGER,
    position            INTEGER NOT NULL,
    last_served_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_trending_cache_valid  ON trending_cache(valid_until);
CREATE INDEX IF NOT EXISTS idx_trending_cache_repo   ON trending_cache(owner_repo);

-- Phase 3: patter_history is the dedup + audit table for the patter tier.
-- content_hash is SHA1 of the stripped script text; references_json is the
-- list of covered_repos.url the patter referenced. See PHASE_3_DESIGN.md §7.
CREATE TABLE IF NOT EXISTS patter_history (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at        TEXT NOT NULL,
    content_hash        TEXT NOT NULL,
    references_json     TEXT NOT NULL,
    segment_id          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_patter_history_hash   ON patter_history(content_hash, generated_at);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Persistence:
    """Async wrapper around a single sqlite3 connection. Mirrors Module 1's
    pattern: `check_same_thread=False` + an asyncio.Lock for serialization,
    so cross-thread-pool dispatch from asyncio.to_thread doesn't trip the
    SQLite thread-check (lesson learned in Module 1 Phase 3)."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        def _connect() -> sqlite3.Connection:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._db_path),
                isolation_level=None,         # autocommit
                check_same_thread=False,      # see docstring
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            return conn

        self._conn = await asyncio.to_thread(_connect)
        logger.info("producer_persistence.open", extra={"path": str(self._db_path)})

    async def close(self) -> None:
        if self._conn is None:
            return
        conn = self._conn
        self._conn = None
        await asyncio.to_thread(conn.close)

    # ─── script_queue ───────────────────────────────────────────────────

    async def enqueue_script(
        self,
        *,
        segment_id: str,
        repo_url: str | None,
        tier: str,
        script_text: str,
        markers_json: str,
    ) -> None:
        """Insert a generated, validated script as state=queued."""
        async with self._lock:
            assert self._conn is not None
            now = _now_iso()
            await asyncio.to_thread(
                self._conn.execute,
                """
                INSERT INTO script_queue
                    (segment_id, repo_url, tier, script_text, markers_json,
                     state, generated_at, queued_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (segment_id, repo_url, tier, script_text, markers_json,
                 STATE_QUEUED, now, now),
            )

    async def pop_oldest_queued(self) -> dict | None:
        """Atomically mark the oldest queued row as feeding and return it.

        Race-safe: read + write happen under `self._lock`, so two concurrent
        feeder loops (we have one, but defensive) can't double-feed.
        """
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    """
                    SELECT segment_id, repo_url, tier, script_text, markers_json,
                           generated_at, queued_at
                      FROM script_queue
                     WHERE state = ?
                     ORDER BY queued_at ASC
                     LIMIT 1
                    """,
                    (STATE_QUEUED,),
                ).fetchone()
            )
            if row is None:
                return None
            segment_id = row[0]
            await asyncio.to_thread(
                self._conn.execute,
                "UPDATE script_queue SET state = ?, fed_at = ? WHERE segment_id = ?",
                (STATE_FEEDING, _now_iso(), segment_id),
            )
            return {
                "segment_id": segment_id,
                "repo_url": row[1],
                "tier": row[2],
                "script_text": row[3],
                "markers_json": row[4],
                "generated_at": row[5],
                "queued_at": row[6],
            }

    async def count_queued(self) -> int:
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT COUNT(*) FROM script_queue WHERE state = ?",
                    (STATE_QUEUED,),
                ).fetchone()
            )
            return int(row[0]) if row else 0

    # ─── backlog (Phase 3) ──────────────────────────────────────────────

    async def upsert_backlog_entry(self, url: str, notes: str) -> None:
        """Insert if new, update `notes` if `url` already exists. Preserves
        `added_at` and `last_considered_at` on update — only the notes
        field is mutable post-insert."""
        async with self._lock:
            assert self._conn is not None
            now = _now_iso()
            await asyncio.to_thread(
                self._conn.execute,
                """
                INSERT INTO backlog (url, notes, added_at, last_considered_at)
                VALUES (?, ?, ?, NULL)
                ON CONFLICT(url) DO UPDATE SET notes = excluded.notes
                """,
                (url, notes, now),
            )

    async def select_oldest_eligible_backlog(self, *, cooldown_cutoff_iso: str) -> dict | None:
        """Atomic pick + stamp. Returns the backlog row with the oldest
        `last_considered_at` (NULLs first) whose `url` is NOT in
        `covered_repos` with `reviewed_at >= cooldown_cutoff_iso`.

        Updates the returned row's `last_considered_at` so a second call
        without intervening covered_repos changes returns a different row.
        Caller decides whether to actually fetch+generate (the
        last_considered_at stamp is independent of whether we successfully
        produce a script from this entry — see `last_considered_at` field
        semantics in PHASE_3_DESIGN.md §6).
        """
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    """
                    SELECT b.url, b.notes, b.added_at, b.last_considered_at
                      FROM backlog b
                     WHERE b.url NOT IN (
                         SELECT cr.url FROM covered_repos cr
                          WHERE cr.reviewed_at >= ?
                     )
                     ORDER BY (b.last_considered_at IS NULL) DESC,
                              b.last_considered_at ASC
                     LIMIT 1
                    """,
                    (cooldown_cutoff_iso,),
                ).fetchone()
            )
            if row is None:
                return None
            url = row[0]
            await asyncio.to_thread(
                self._conn.execute,
                "UPDATE backlog SET last_considered_at = ? WHERE url = ?",
                (_now_iso(), url),
            )
            return {
                "url": url,
                "notes": row[1],
                "added_at": row[2],
                "last_considered_at": row[3],
            }

    async def count_backlog(self) -> int:
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT COUNT(*) FROM backlog"
                ).fetchone()
            )
            return int(row[0]) if row else 0

    # ─── covered_repos (Phase 2 wires writes; Phase 3 reads cooldowns) ─

    async def mark_covered(
        self,
        *,
        url: str,
        last_segment_id: str,
        summary: str | None = None,
        sentiment: str | None = None,
    ) -> None:
        """Insert (or update) a covered_repos row. Driven by word_tracker
        on [SEG_END] arrival in Phase 2; surfaced here for Phase 3's
        cooldown queries and patter context."""
        async with self._lock:
            assert self._conn is not None
            now = _now_iso()
            await asyncio.to_thread(
                self._conn.execute,
                """
                INSERT INTO covered_repos (url, last_segment_id, summary, sentiment, reviewed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    last_segment_id = excluded.last_segment_id,
                    summary         = COALESCE(excluded.summary, covered_repos.summary),
                    sentiment       = COALESCE(excluded.sentiment, covered_repos.sentiment),
                    reviewed_at     = excluded.reviewed_at
                """,
                (url, last_segment_id, summary, sentiment, now),
            )

    async def list_recent_covered(self, *, limit: int = 10) -> list[dict]:
        """Last N covered repos ordered by reviewed_at DESC. Used by the
        patter tier to build callback context."""
        async with self._lock:
            assert self._conn is not None
            rows = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    """
                    SELECT url, summary, sentiment, reviewed_at
                      FROM covered_repos
                     ORDER BY reviewed_at DESC
                     LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            )
        return [
            {"url": r[0], "summary": r[1], "sentiment": r[2], "reviewed_at": r[3]}
            for r in rows
        ]

    async def count_covered(self) -> int:
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT COUNT(*) FROM covered_repos"
                ).fetchone()
            )
            return int(row[0]) if row else 0

    # ─── patter_history (Phase 3) ───────────────────────────────────────

    async def recent_patter_hashes(self, *, within_seconds: float) -> set[str]:
        """Set of content_hash values seen in patter_history within the last
        `within_seconds`. Used by TieredGenerator to detect near-duplicate
        patter scripts before queueing them."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()
        async with self._lock:
            assert self._conn is not None
            rows = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT content_hash FROM patter_history WHERE generated_at >= ?",
                    (cutoff,),
                ).fetchall()
            )
        return {r[0] for r in rows}

    async def record_patter_history(
        self, *, content_hash: str, references_json: str, segment_id: str,
    ) -> None:
        """Append a patter_history row. Called after the patter script is
        successfully enqueued (post-validate, post-dedup-clear)."""
        async with self._lock:
            assert self._conn is not None
            await asyncio.to_thread(
                self._conn.execute,
                """
                INSERT INTO patter_history (generated_at, content_hash, references_json, segment_id)
                VALUES (?, ?, ?, ?)
                """,
                (_now_iso(), content_hash, references_json, segment_id),
            )

    # ─── estimated speech (existing) ────────────────────────────────────

    async def estimated_speech_seconds_queued(self) -> float:
        """Sum-of-script-lengths-as-words / 2.5 wps. Approximate.

        Used by the generator loop to decide whether the queue is "deep
        enough" (the queue_target_minutes config). Cheap enough to run
        every cycle (~10ms even at 1K queued rows).
        """
        async with self._lock:
            assert self._conn is not None
            rows = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT script_text FROM script_queue WHERE state = ?",
                    (STATE_QUEUED,),
                ).fetchall()
            )
        total_words = 0
        for (text,) in rows:
            total_words += len(text.split())
        # Mirror Module 1's _SPEECH_UNITS_PER_SEC = 2.5.
        return total_words / 2.5
