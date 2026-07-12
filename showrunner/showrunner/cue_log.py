"""Durable cue lifecycle logging.

The browser pipeline already emits cue lifecycle log lines. This module mirrors
that same lifecycle into the shared observability SQLite DB so operators can
query cue timing, failures, and authored-but-never-fired cues after a run.

One row is written when a cue is authored for a segment. The row is updated when
the cue fires and finishes executing. If a row never gets an execution result,
that cue was authored but did not fire or complete.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cues (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id   TEXT NOT NULL,
    op           TEXT,
    target       TEXT,
    char_offset  INTEGER,
    lead_ms      REAL,
    authored_utc REAL,
    fired_utc    REAL,
    exec_started_utc REAL,
    exec_ended_utc   REAL,
    lag_ms       REAL,
    exec_ms      REAL,
    result       TEXT,
    detail       TEXT
);
CREATE INDEX IF NOT EXISTS cue_segment ON cues(segment_id);
CREATE INDEX IF NOT EXISTS cue_authored ON cues(authored_utc);
"""


class CueLog:
    """Fail-soft writer for per-cue observability rows."""

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None
        self._last_error_log = 0.0

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA)
            self._conn = conn
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def _guarded(self, op: str, fn: Callable[[sqlite3.Connection], None]) -> None:
        try:
            fn(self._connect())
        except sqlite3.Error as e:
            now = time.monotonic()
            if now - self._last_error_log > 60.0:
                self._last_error_log = now
                logger.warning("cue_log.write_failed op=%s error=%s", op, str(e)[:160])
            self.close()

    def record_authored(self, segment_id: str, markers_json: str | list) -> None:
        """Insert one row per CUE marker when a segment is armed."""
        try:
            markers = json.loads(markers_json) if isinstance(markers_json, str) else markers_json
        except (ValueError, TypeError):
            return
        if not isinstance(markers, list):
            return

        now = time.time()
        rows = []
        for marker in markers:
            if not isinstance(marker, dict) or marker.get("type") != "CUE":
                continue
            payload = marker.get("payload")
            try:
                cue = json.loads(payload) if isinstance(payload, str) else (payload or {})
            except (ValueError, TypeError):
                cue = {}
            rows.append(
                (
                    segment_id,
                    cue.get("op"),
                    (cue.get("target") or "")[:200] or None,
                    marker.get("char_offset"),
                    cue.get("lead_ms"),
                    now,
                )
            )

        if not rows:
            return

        def _write(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "INSERT INTO cues (segment_id, op, target, char_offset, lead_ms, authored_utc) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

        self._guarded("record_authored", _write)

    def record_result(
        self,
        segment_id: str,
        *,
        op: str | None,
        target: str | None,
        fired_wall_ms: float | None,
        exec_started_wall_ms: float,
        exec_ended_wall_ms: float,
        lag_ms: float | None,
        exec_ms: float | None,
        result: str,
        detail: str | None,
    ) -> None:
        """Attach an execution outcome to the oldest unresolved matching cue."""
        target_value = (target or "")[:200] or None
        fired_utc = fired_wall_ms / 1000.0 if fired_wall_ms else None
        values = (
            fired_utc,
            exec_started_wall_ms / 1000.0,
            exec_ended_wall_ms / 1000.0,
            lag_ms,
            exec_ms,
            result,
            (detail or "")[:300] or None,
        )

        def _write(conn: sqlite3.Connection) -> None:
            cur = conn.execute(
                """
                UPDATE cues SET fired_utc=?, exec_started_utc=?, exec_ended_utc=?,
                                lag_ms=?, exec_ms=?, result=?, detail=?
                WHERE id = (
                    SELECT id FROM cues
                    WHERE segment_id = ? AND result IS NULL
                      AND (op IS ? OR op = ?) AND (target IS ? OR target = ?)
                    ORDER BY id LIMIT 1
                )
                """,
                (*values, segment_id, op, op, target_value, target_value),
            )
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT INTO cues (segment_id, op, target, fired_utc, exec_started_utc, "
                    "exec_ended_utc, lag_ms, exec_ms, result, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (segment_id, op, target_value, *values),
                )

        self._guarded("record_result", _write)
