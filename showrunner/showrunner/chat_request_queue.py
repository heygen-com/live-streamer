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
