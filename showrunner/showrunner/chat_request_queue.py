"""Showrunner-side reader for the chat_ingester's SQLite queue.

This module is the SECOND of two seams in the chat-boss design:
  - chat_ingester/queue_store.py  (writer side: schema + INSERT)
  - showrunner/chat_request_queue.py  (reader side: SELECT + UPDATE)

Both open the same `state/chat_queue.sqlite` file in WAL mode, so the
single-writer / single-reader pattern is lock-free in practice.

Reader-side API (everything the autonomous_loop needs):
  - peek_head() → ChatRequest | None        — oldest pending row
  - mark_fired(id)                          — row is about to be pushed
  - mark_skipped(id, reason)                — drop without firing
  - mark_failed(id, reason)                 — fired but execution failed

No bulk operations. The showrunner processes at most one chat request
per planner iteration.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatRequest:
    """A pending chat-submitted repo request, as the showrunner sees it.

    Fields mirror the SQLite row but only the ones the autonomous_loop
    cares about. We don't expose `enqueued_at` or `status` — those are
    queue-internal.
    """
    id: int
    twitch_user: str
    twitch_msg_id: str
    github_url: str
    github_repo: str
    ack_text: str
    ack_source: str  # 'llm' | 'template' | 'template_bad_url'


class ChatRequestQueue:
    """Reader-side SQLite client.

    Owns its own connection (separate from the ingester's). Opens in WAL
    mode so a fresh DB created by this side stays compatible if the
    ingester reads it back.

    Single-threaded by design — the autonomous_loop calls peek/mark from
    one asyncio worker. If a future change tries to call this from
    multiple workers, the sqlite3 connection's check_same_thread=False
    keeps things safe but doesn't make operations atomic. Don't.
    """

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> "ChatRequestQueue":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        # If the DB doesn't exist yet (ingester hasn't run), open will
        # create an empty file. peek_head() then returns None until the
        # ingester writes the schema. That's intentional — the
        # showrunner starts cleanly whether or not chat is running.
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Wait up to 5s for a write lock instead of erroring out instantly.
        # Without this, a momentary lock from the chat_ingester writer (or a
        # WAL checkpoint) surfaced as "database is locked" on every contending
        # read — 844 reactor read-failures in one run, blinding the chat
        # reactor for whole windows (and stale-pruning chat before it reached
        # the LLM). busy_timeout makes the read briefly retry instead.
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        logger.info("chat_request_queue.open path=%s", self._db_path)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @contextmanager
    def _cursor(self):
        if self._conn is None:
            self.open()
        assert self._conn is not None
        cur = self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def peek_head(self) -> ChatRequest | None:
        """Return the oldest pending request, or None if queue is empty
        (or the schema doesn't exist yet — the ingester hasn't started).

        Does NOT mutate the row. Caller MUST call `mark_fired` or
        `mark_skipped` after a successful peek, or the same row will
        be returned on the next call.
        """
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    SELECT id, twitch_user, twitch_msg_id, github_url,
                           github_repo, ack_text, ack_source
                    FROM chat_requests
                    WHERE status = 'pending'
                    ORDER BY enqueued_at ASC, id ASC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
        except sqlite3.OperationalError as e:
            # Most common: "no such table" because the ingester hasn't
            # initialized the schema yet. Return None — showrunner falls
            # back to its normal autonomous behavior.
            if "no such table" in str(e).lower():
                logger.debug("chat_request_queue.peek_head no_schema_yet")
                return None
            raise
        if row is None:
            return None
        return ChatRequest(
            id=int(row[0]),
            twitch_user=str(row[1]),
            twitch_msg_id=str(row[2]),
            github_url=str(row[3]),
            github_repo=str(row[4]),
            ack_text=str(row[5]),
            ack_source=str(row[6]),
        )

    def peek_at(self, offset: int) -> "ChatRequest | None":
        """Look at the pending row at `offset` positions from the head (0-based).

        Used by the §7+§8 selector's Phase A chat-walk to identify
        consecutive duplicate submissions without mutating any rows. The
        caller mark_skipped's any consumed rows ONLY on compile success.
        Returns None if no such row exists or schema isn't initialized.
        """
        if offset < 0:
            return None
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    SELECT id, twitch_user, twitch_msg_id, github_url,
                           github_repo, ack_text, ack_source
                    FROM chat_requests
                    WHERE status = 'pending'
                    ORDER BY enqueued_at ASC, id ASC
                    LIMIT 1 OFFSET ?
                    """,
                    (int(offset),),
                )
                row = cur.fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                logger.debug("chat_request_queue.peek_at no_schema_yet")
                return None
            raise
        if row is None:
            return None
        return ChatRequest(
            id=int(row[0]),
            twitch_user=str(row[1]),
            twitch_msg_id=str(row[2]),
            github_url=str(row[3]),
            github_repo=str(row[4]),
            ack_text=str(row[5]),
            ack_source=str(row[6]),
        )

    def mark_fired(self, request_id: int) -> None:
        """Mark a request as fired — about to be pushed to HeyGen.

        Idempotent: a second call on the same id is a no-op (UPDATE
        affects 0 rows because status is already 'fired')."""
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE chat_requests
                SET status = 'fired', fired_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now, request_id),
            )
            affected = cur.rowcount
        assert self._conn is not None
        self._conn.commit()
        logger.info(
            "chat_request_queue.fired id=%s affected_rows=%s",
            request_id, affected,
        )

    def mark_skipped(self, request_id: int, reason: str) -> None:
        """Drop a request without firing (e.g., expired, host-locked,
        bad URL discovered post-enqueue)."""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE chat_requests
                SET status = 'skipped', skip_reason = ?
                WHERE id = ? AND status = 'pending'
                """,
                (reason[:200], request_id),
            )
            affected = cur.rowcount
        assert self._conn is not None
        self._conn.commit()
        logger.info(
            "chat_request_queue.skipped id=%s reason=%s affected_rows=%s",
            request_id, reason[:80], affected,
        )

    def mark_failed(self, request_id: int, reason: str) -> None:
        """A scene was fired but failed downstream (e.g., browser
        crashed mid-navigate). Record the failure but don't try to
        replay — the avatar already spoke the ack."""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE chat_requests
                SET status = 'failed', skip_reason = ?
                WHERE id = ?
                """,
                (reason[:200], request_id),
            )
        assert self._conn is not None
        self._conn.commit()
        logger.warning(
            "chat_request_queue.failed id=%s reason=%s",
            request_id, reason[:120],
        )


@dataclass(frozen=True)
class VibeMessage:
    """A single un-consumed chat message from the chat_vibe buffer."""
    id: int
    twitch_user: str
    text: str
    enqueued_at: str  # ISO UTC


class ChatVibeBuffer:
    """Reader for the chat_vibe SQLite buffer.

    Sibling to `ChatRequestQueue`. Used by the autonomous_loop at natural
    episode-transition points to:
      1. Prune stale unconsumed rows (>5 min) so old vibes don't bleed
         into a fresh episode after a long autonomous run.
      2. Read pending (unconsumed) rows.
      3. Mark them consumed after the showrunner has used them for one
         vibe-summary LLM call.

    The buffer ITSELF is just data. The summarization (one Haiku call
    that turns N messages into a single mood tag) lives in
    `chat_vibe_summarizer.py` so the table can be exercised in isolation
    by tests.

    Opens the SAME SQLite file as ChatRequestQueue (state/chat_queue.sqlite).
    The chat_ingester creates the chat_vibe table; this reader assumes it
    exists. If the schema isn't initialized yet (ingester hasn't run),
    `flush_pending()` returns [] — same graceful path as ChatRequestQueue.
    """

    # Default stale-message TTL. Anything older than this when we flush
    # is dropped without making it to the LLM. 5 minutes covers a long
    # episode without letting a stale vibe from before a 10-minute repo
    # affect the next one.
    _STALE_TTL_SEC = 300

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> "ChatVibeBuffer":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Wait up to 5s for a write lock instead of erroring out instantly.
        # Without this, a momentary lock from the chat_ingester writer (or a
        # WAL checkpoint) surfaced as "database is locked" on every contending
        # read — 844 reactor read-failures in one run, blinding the chat
        # reactor for whole windows (and stale-pruning chat before it reached
        # the LLM). busy_timeout makes the read briefly retry instead.
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        logger.info("chat_vibe_buffer.open path=%s", self._db_path)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @contextmanager
    def _cursor(self):
        if self._conn is None:
            self.open()
        assert self._conn is not None
        cur = self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def flush_pending(self, *, stale_ttl_sec: int | None = None) -> list[VibeMessage]:
        """Return all unconsumed messages, after pruning stale ones.

        The flush is two-phase by design:
          1. DELETE rows where consumed_at IS NULL AND enqueued_at <
             NOW - stale_ttl_sec (prune stale).
          2. SELECT the surviving unconsumed rows.

        Caller (the showrunner) gets the fresh set, runs the vibe summary
        LLM call, and then calls `mark_consumed(ids)` once with the ids
        the LLM actually saw. If the summarizer fails AFTER this method
        returns, the caller should NOT mark_consumed — the messages stay
        pending and get picked up on the next flush.

        Schema-missing path: returns [] if the chat_vibe table doesn't
        exist yet (ingester hasn't started). Matches ChatRequestQueue's
        graceful behavior.
        """
        ttl = self._STALE_TTL_SEC if stale_ttl_sec is None else stale_ttl_sec
        cutoff = (
            datetime.now(timezone.utc).timestamp() - ttl
        )
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        try:
            with self._cursor() as cur:
                # Prune stale unconsumed rows AND consumed rows past the TTL.
                # 2026-06-04: consumed rows used to be permanent (mark_consumed
                # only sets consumed_at, nothing deleted them), so the table
                # grew unbounded over a long hands-off run. Same cutoff.
                cur.execute(
                    "DELETE FROM chat_vibe "
                    "WHERE (consumed_at IS NULL AND enqueued_at < ?) "
                    "   OR (consumed_at IS NOT NULL AND consumed_at < ?)",
                    (cutoff_iso, cutoff_iso),
                )
                pruned = cur.rowcount
                # Now read what remains.
                cur.execute(
                    """
                    SELECT id, twitch_user, text, enqueued_at
                    FROM chat_vibe
                    WHERE consumed_at IS NULL
                    ORDER BY enqueued_at ASC, id ASC
                    """
                )
                rows = cur.fetchall()
            assert self._conn is not None
            self._conn.commit()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                # Ingester hasn't initialized the schema yet — nothing
                # in the buffer, no point logging an error.
                return []
            raise
        if pruned:
            logger.debug(
                "chat_vibe_buffer.pruned_stale count=%s ttl_sec=%s",
                pruned, ttl,
            )
        return [
            VibeMessage(
                id=int(r[0]),
                twitch_user=str(r[1]),
                text=str(r[2]),
                enqueued_at=str(r[3]),
            )
            for r in rows
        ]

    def mark_consumed(self, ids: list[int]) -> None:
        """Mark the given rows consumed (so the next flush ignores them).

        Idempotent — already-consumed rows are unaffected.
        """
        if not ids:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cur:
            cur.executemany(
                "UPDATE chat_vibe SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                [(now, i) for i in ids],
            )
        assert self._conn is not None
        self._conn.commit()
        logger.info("chat_vibe_buffer.consumed count=%s", len(ids))


@dataclass(frozen=True)
class ChatEvent:
    """A single un-consumed chat message from the unified chat_events stream.

    Carries both plain chatter and URL drops; `github_url`/`github_repo` are
    populated only for URL messages. The reactor uses this single feed to
    decide — per LLM call — whether the avatar should react, and to phrase
    URL-aware reactions without re-parsing the text.
    """
    id: int
    twitch_user: str
    text: str
    enqueued_at: str  # ISO UTC
    github_url: str | None = None
    github_repo: str | None = None


class ChatEventBuffer:
    """Reader for the unified `chat_events` SQLite stream.

    2026-05-29: supersedes ChatVibeBuffer. The chat_ingester now writes EVERY
    chat message (URL or not) to chat_events, so the reactor sees one
    ordered feed instead of split URL / vibe tables. Submitter + repo come
    through directly on URL rows — no second lookup needed.

    Opens the same `state/chat_queue.sqlite` file as ChatRequestQueue. The
    chat_ingester creates the chat_events table; if the schema isn't
    initialized yet (ingester hasn't run), `flush_pending()` returns [] —
    same graceful path as the older buffers.
    """

    # Stale-message TTL. Anything older than this when we flush is dropped
    # without making it to the LLM. 5 minutes covers a long episode without
    # letting a stale chat moment from before a 10-minute repo bleed into
    # the next one.
    _STALE_TTL_SEC = 300

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> "ChatEventBuffer":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Wait up to 5s for a write lock instead of erroring out instantly.
        # Without this, a momentary lock from the chat_ingester writer (or a
        # WAL checkpoint) surfaced as "database is locked" on every contending
        # read — 844 reactor read-failures in one run, blinding the chat
        # reactor for whole windows (and stale-pruning chat before it reached
        # the LLM). busy_timeout makes the read briefly retry instead.
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        logger.info("chat_event_buffer.open path=%s", self._db_path)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @contextmanager
    def _cursor(self):
        if self._conn is None:
            self.open()
        assert self._conn is not None
        cur = self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def flush_pending(self, *, stale_ttl_sec: int | None = None) -> list[ChatEvent]:
        """Return all unconsumed events, after pruning stale ones.

        Two-phase: prune stale rows, then SELECT what remains. Schema-missing
        returns [] — matches ChatRequestQueue's graceful behavior.

        Caller (the reactor) gets the fresh set, sends to the LLM, decides
        narration-or-NONE, and ALWAYS calls `mark_consumed(ids)` — even on
        NONE — so the same dead batch isn't re-processed forever.
        """
        ttl = self._STALE_TTL_SEC if stale_ttl_sec is None else stale_ttl_sec
        cutoff_sec = datetime.now(timezone.utc).timestamp() - ttl
        cutoff_iso = datetime.fromtimestamp(cutoff_sec, tz=timezone.utc).isoformat()
        try:
            with self._cursor() as cur:
                # 2026-06-04: also drop CONSUMED rows past the TTL — they used
                # to be permanent, growing the table unbounded over a long run.
                cur.execute(
                    "DELETE FROM chat_events "
                    "WHERE (consumed_at IS NULL AND enqueued_at < ?) "
                    "   OR (consumed_at IS NOT NULL AND consumed_at < ?)",
                    (cutoff_iso, cutoff_iso),
                )
                pruned = cur.rowcount
                cur.execute(
                    """
                    SELECT id, twitch_user, text, enqueued_at,
                           github_url, github_repo
                    FROM chat_events
                    WHERE consumed_at IS NULL
                    ORDER BY enqueued_at ASC, id ASC
                    """
                )
                rows = cur.fetchall()
            assert self._conn is not None
            self._conn.commit()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                return []
            raise
        if pruned:
            logger.debug(
                "chat_event_buffer.pruned_stale count=%s ttl_sec=%s",
                pruned, ttl,
            )
        return [
            ChatEvent(
                id=int(r[0]),
                twitch_user=str(r[1]),
                text=str(r[2]),
                enqueued_at=str(r[3]),
                github_url=str(r[4]) if r[4] is not None else None,
                github_repo=str(r[5]) if r[5] is not None else None,
            )
            for r in rows
        ]

    def mark_consumed(self, ids: list[int]) -> None:
        """Mark the given rows consumed (next flush ignores them). Idempotent."""
        if not ids:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._cursor() as cur:
            cur.executemany(
                "UPDATE chat_events SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                [(now, i) for i in ids],
            )
        assert self._conn is not None
        self._conn.commit()
        logger.info("chat_event_buffer.consumed count=%s", len(ids))
