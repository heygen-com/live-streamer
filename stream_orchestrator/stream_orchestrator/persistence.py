"""SQLite-backed audit log for sessions.

Not state-recovery storage. The orchestrator is allowed to lose all in-memory
state on crash (see ARCHITECTURE.md §4.2). This DB exists so you can audit
any minute of a 24h run without watching the live logs.

Single table:
    sessions(stream_id, started_at, ended_at, end_reason, status_history JSON,
             total_bytes_pushed, total_speech_sec, rotation_index)

Phase 1 inserts one row per session and updates it on terminal status. Status
history is appended to in-place as a JSON array of `{at, status}`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .obslog import ObsLog
from .session import Session


logger = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    stream_id          TEXT PRIMARY KEY,
    started_at         TEXT NOT NULL,
    ended_at           TEXT,
    end_reason         TEXT,
    status_history     TEXT NOT NULL DEFAULT '[]',
    total_bytes_pushed INTEGER NOT NULL DEFAULT 0,
    total_speech_sec   REAL    NOT NULL DEFAULT 0.0,
    rotation_index     INTEGER NOT NULL,
    last_status        TEXT NOT NULL DEFAULT 'pending'
);
"""


class Persistence:
    """Thin async wrapper around a single sqlite3 connection.

    SQLite is blocking; we hand each operation off to `asyncio.to_thread` so
    the event loop isn't held. All writes serialize through a single Lock —
    SQLite's "database is locked" errors aren't worth fighting.
    """

    def __init__(self, db_path: Path, obslog: ObsLog | None = None):
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        # Observability piggyback (2026-07-11): session lifecycle already
        # flows through record_session_start/_end, so the wide
        # session_summary rows are written here instead of adding a second
        # set of supervisor call sites. ObsLog is fail-soft by contract.
        self._obslog = obslog

    async def open(self) -> None:
        def _connect() -> sqlite3.Connection:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            # check_same_thread=False is required because we hand DB ops off
            # to asyncio.to_thread, which may use a different worker thread
            # than the one that created the connection. Our `self._lock`
            # already serializes access, so disabling the thread check is
            # safe — operations never run concurrently against this conn.
            conn = sqlite3.connect(
                str(self._db_path),
                isolation_level=None,    # autocommit
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            return conn

        self._conn = await asyncio.to_thread(_connect)
        logger.info("persistence.open", extra={"path": str(self._db_path)})

    async def close(self) -> None:
        if self._conn is None:
            return
        conn = self._conn
        self._conn = None
        await asyncio.to_thread(conn.close)

    async def record_session_start(self, session: Session, rotation_index: int) -> None:
        async with self._lock:
            assert self._conn is not None
            await asyncio.to_thread(
                self._conn.execute,
                "INSERT OR REPLACE INTO sessions (stream_id, started_at, status_history, rotation_index, last_status) VALUES (?, ?, ?, ?, ?)",
                (
                    session.stream_id,
                    session.started_at_wall.isoformat(),
                    json.dumps([{"at": session.started_at_wall.isoformat(), "status": "pending"}]),
                    rotation_index,
                    "pending",
                ),
            )
        if self._obslog is not None:
            await self._obslog.session_started(session.stream_id, rotation_index=rotation_index)

    async def append_status(self, session: Session) -> None:
        """Append the current status to status_history if it differs from the
        last recorded value. Cheap to call often — short-circuits on no-change."""
        async with self._lock:
            assert self._conn is not None
            row = await asyncio.to_thread(
                lambda: self._conn.execute(  # type: ignore[union-attr]
                    "SELECT last_status, status_history FROM sessions WHERE stream_id = ?",
                    (session.stream_id,),
                ).fetchone()
            )
            if row is None:
                return
            last_status, history_json = row
            if last_status == session.last_status:
                return
            history = json.loads(history_json)
            history.append({"at": datetime.now(timezone.utc).isoformat(), "status": session.last_status})
            await asyncio.to_thread(
                self._conn.execute,
                "UPDATE sessions SET last_status = ?, status_history = ? WHERE stream_id = ?",
                (session.last_status, json.dumps(history), session.stream_id),
            )

    async def record_session_end(self, session: Session, end_reason: str | None) -> None:
        async with self._lock:
            assert self._conn is not None
            await asyncio.to_thread(
                self._conn.execute,
                """
                UPDATE sessions SET
                    ended_at = ?,
                    end_reason = ?,
                    total_bytes_pushed = ?,
                    total_speech_sec = ?,
                    last_status = ?
                WHERE stream_id = ?
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    end_reason or session.end_reason,
                    session.bytes_pushed_by_us,
                    session.cumulative_speech_seconds,
                    session.last_status,
                    session.stream_id,
                ),
            )
        if self._obslog is not None:
            await self._obslog.session_ended(
                session.stream_id,
                end_reason=end_reason or session.end_reason,
                last_status=session.last_status,
                appends=session.append_count,
                bytes_pushed=session.bytes_pushed_by_us,
                speech_sec=session.cumulative_speech_seconds,
            )

    async def update_counters(self, session: Session) -> None:
        """Periodic counter snapshot — call from a slow audit task."""
        async with self._lock:
            assert self._conn is not None
            await asyncio.to_thread(
                self._conn.execute,
                "UPDATE sessions SET total_bytes_pushed = ?, total_speech_sec = ? WHERE stream_id = ?",
                (session.bytes_pushed_by_us, session.cumulative_speech_seconds, session.stream_id),
            )
