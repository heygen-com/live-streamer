"""Durable event log for multi-day stream memory and recovery."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .events import EventType, StreamEvent


_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_log (
    id          TEXT PRIMARY KEY,
    type        TEXT NOT NULL,
    segment_id  TEXT,
    session_id  TEXT,
    created_at  TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_log_created_at ON event_log(created_at);
CREATE INDEX IF NOT EXISTS idx_event_log_type_created_at ON event_log(type, created_at);
CREATE INDEX IF NOT EXISTS idx_event_log_segment_id ON event_log(segment_id);
CREATE INDEX IF NOT EXISTS idx_event_log_session_id ON event_log(session_id);

CREATE TABLE IF NOT EXISTS memory_snapshot (
    key          TEXT PRIMARY KEY,
    updated_at   TEXT NOT NULL,
    summary      TEXT NOT NULL,
    source_event_id TEXT
);
"""


class EventLog:
    """Small SQLite event store.

    The showrunner should append everything meaningful here: segment state
    transitions, cue/action outcomes, memory compactions, health samples, and
    errors. After a restart, the control plane reconstructs "what was I doing"
    from this log instead of guessing.
    """

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None
        # HeyGen session id (= M1 stream_id = Temporal workflow_id = the
        # Datadog join key), stamped on every row so the showrunner timeline
        # joins to M1/backend records by one key (OBSERVABILITY_DESIGN.md §2).
        # Set/updated via set_session_id() as the loop observes M1's runtime
        # status — sessions rotate mid-run, so this is mutable, not a ctor arg.
        self._session_id: str | None = None

    def set_session_id(self, session_id: str | None) -> None:
        self._session_id = session_id

    def open(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        # Archived-then-restored DBs from before 2026-07-11 lack the column.
        try:
            self._conn.execute("ALTER TABLE event_log ADD COLUMN session_id TEXT")
        except sqlite3.OperationalError:
            pass  # already present (the normal case)

    def close(self) -> None:
        if self._conn is None:
            return
        self._conn.close()
        self._conn = None

    def append(self, event: StreamEvent) -> StreamEvent:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO event_log (id, type, segment_id, session_id, created_at, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.type.value,
                event.segment_id,
                self._session_id,
                event.created_at,
                json.dumps(event.payload, sort_keys=True),
            ),
        )
        return event

    def recent(self, *, limit: int = 100) -> list[dict]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT id, type, segment_id, created_at, payload_json
              FROM event_log
             ORDER BY created_at DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def by_type(self, event_type: EventType, *, limit: int = 100) -> list[dict]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT id, type, segment_id, created_at, payload_json
              FROM event_log
             WHERE type = ?
             ORDER BY created_at DESC
             LIMIT ?
            """,
            (event_type.value, limit),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def latest_segment_state(self, segment_id: str) -> dict | None:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT id, type, segment_id, created_at, payload_json
              FROM event_log
             WHERE segment_id = ?
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (segment_id,),
        ).fetchone()
        return _row_to_dict(rows) if rows else None

    def upsert_memory_snapshot(self, *, key: str, summary: str, updated_at: str, source_event_id: str | None = None) -> None:
        conn = self._require_conn()
        conn.execute(
            """
            INSERT INTO memory_snapshot (key, updated_at, summary, source_event_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                updated_at = excluded.updated_at,
                summary = excluded.summary,
                source_event_id = excluded.source_event_id
            """,
            (key, updated_at, summary, source_event_id),
        )

    def memory_snapshots(self) -> dict[str, dict[str, str | None]]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT key, updated_at, summary, source_event_id
              FROM memory_snapshot
             ORDER BY key ASC
            """
        ).fetchall()
        return {
            key: {
                "updated_at": updated_at,
                "summary": summary,
                "source_event_id": source_event_id,
            }
            for key, updated_at, summary, source_event_id in rows
        }

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("EventLog.open() must be called before use")
        return self._conn


def _row_to_dict(row: tuple) -> dict:
    event_id, event_type, segment_id, created_at, payload_json = row
    return {
        "id": event_id,
        "type": event_type,
        "segment_id": segment_id,
        "created_at": created_at,
        "payload": json.loads(payload_json),
    }

