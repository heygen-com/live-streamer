"""Observability event store — the single local system of record.

One WAL-mode SQLite DB (default `<repo>/state/observability.sqlite`) holding
the local timeline:

    session_summary — ONE wide row per HeyGen session (the canonical log
                      line): start/end, cause-taxonomy `end_cause`, counters.
                      `session_id` is the HeyGen stream id.
    segments        — one row per showrunner push (accepted AND rejected).
    events          — generic structured events, keyed by session/segment.
    restarts        — cause-tagged process restarts (planned vs crash).
    samples         — 5-10 s flight recorder (player clock / OBS / runway;
                      written from Phase 2 onward).
    minute_health   — the SLO ledger (written by slo_writer, Phase 3).

Every method is FAIL-SOFT: observability must never take down the stream.
Errors are logged (throttled) and swallowed. All timestamps are UTC unix
epoch seconds (REAL) — no ISO strings, no timezones to reconcile.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts_utc      REAL NOT NULL,
    session_id  TEXT,
    segment_id  TEXT,
    component   TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    severity    TEXT NOT NULL DEFAULT 'info',
    attrs       TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ev_session ON events(session_id, ts_utc);
CREATE INDEX IF NOT EXISTS ev_type    ON events(event_type, ts_utc);
CREATE INDEX IF NOT EXISTS ev_ts      ON events(ts_utc);

CREATE TABLE IF NOT EXISTS session_summary (
    session_id        TEXT PRIMARY KEY,
    previous_session  TEXT,
    workflow_id       TEXT,
    started_utc       REAL,
    ended_utc         REAL,
    lifetime_sec      REAL,
    end_cause         TEXT,
    end_detail        TEXT,
    rotation_index    INTEGER,
    segments_pushed   INTEGER NOT NULL DEFAULT 0,
    segments_rejected INTEGER NOT NULL DEFAULT 0,
    appends           INTEGER,
    bytes_pushed      INTEGER,
    speech_sec        REAL,
    last_status       TEXT,
    notes             TEXT
);

CREATE TABLE IF NOT EXISTS segments (
    segment_id   TEXT PRIMARY KEY,
    session_id   TEXT,
    pushed_utc   REAL,
    accepted     INTEGER,
    reject_reason TEXT,
    script_chars INTEGER,
    marker_count INTEGER,
    runway_before REAL,
    runway_after  REAL,
    clock_source  TEXT,
    buffered_bytes INTEGER,
    append_latency_ms REAL,
    first_word_utc REAL
);
CREATE INDEX IF NOT EXISTS seg_session ON segments(session_id, pushed_utc);

CREATE TABLE IF NOT EXISTS restarts (
    ts_utc    REAL NOT NULL,
    component TEXT NOT NULL,
    cause     TEXT NOT NULL,
    detail    TEXT
);

CREATE TABLE IF NOT EXISTS samples (
    ts_utc     REAL NOT NULL,
    session_id TEXT,
    kind       TEXT NOT NULL,
    attrs      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS smp ON samples(kind, ts_utc);

CREATE TABLE IF NOT EXISTS minute_health (
    minute_utc      INTEGER PRIMARY KEY,
    session_id      TEXT,
    live            INTEGER,
    speaking        INTEGER,
    clock_advancing INTEGER,
    obs_streaming   INTEGER,
    twitch_live     INTEGER,
    good            INTEGER,
    fault           TEXT
);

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

CREATE TABLE IF NOT EXISTS _meta (key TEXT PRIMARY KEY, value TEXT);
"""

_SCHEMA_VERSION = "3"


def classify_end_cause(end_reason: str | None, last_status: str | None = None) -> str:
    """Map raw end_reason strings onto the fixed dashboard taxonomy.

    Raw input is preserved in end_detail.
    """
    r = (end_reason or "").lower()
    if not r:
        return "unknown"
    if "planned_rotation" in r or "supervisor_exit" in r or "supervisor_cancelled" in r:
        # supervisor_cancelled = the SIGTERM teardown path restart-stack takes
        # on every rotation (observed 2026-07-12: all rotations landed there,
        # not supervisor_exit).
        return "planned_rotation"
    if "starvation" in r:
        return "starvation_rotate"
    if "zombie" in r:
        return "zombie_rotate"
    if "remote_gone" in r or "404" in r:
        return "remote_gone"
    if "provision" in r or "bootstrap_timeout" in r:
        return "hls_provision_timeout"
    if "insufficient_credit" in r or "402" in r:
        return "credit_402"
    if "idle" in r:
        return "idle_timeout"
    if "operator" in r or "rotate_session" in r:
        return "operator"
    if "crash" in r:
        return "crash"
    return "unknown"


class ObsLog:
    """Async, fail-soft writer over the observability DB.

    Same concurrency shape as `Persistence`: one connection, a single
    asyncio.Lock, blocking ops handed to a worker thread. Other processes
    (showrunner, watchdogs — Phase 2+) open their own WAL connections;
    SQLite WAL handles the multi-writer contention at our event rates.
    """

    def __init__(self, db_path: Path, *, flag_path: Path | None = None, component: str = "m1"):
        self._db_path = db_path
        self._flag_path = flag_path
        self._component = component
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._last_error_log = 0.0
        # Watchdogs that force a rotation know the REAL cause before the
        # session reaches terminal (where end_reason only reflects HeyGen's
        # status). They stage it here; session_ended consumes it.
        self._pending_end_cause: dict[str, str] = {}

    def set_pending_end_cause(self, session_id: str, cause: str) -> None:
        self._pending_end_cause[session_id] = cause

    # ── lifecycle ────────────────────────────────────────────────────

    async def open(self) -> None:
        def _connect() -> sqlite3.Connection:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._db_path), isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA)
            # v1 → v2: append_latency_ms (2026-07-11, Phase 2); v2 → v3:
            # first_word_utc (2026-07-12). CREATE IF NOT EXISTS skips existing
            # tables, so ALTERs cover DBs born earlier.
            for ddl in (
                "ALTER TABLE segments ADD COLUMN append_latency_ms REAL",
                "ALTER TABLE segments ADD COLUMN first_word_utc REAL",
            ):
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            conn.execute(
                "INSERT OR REPLACE INTO _meta (key, value) VALUES ('schema_version', ?)",
                (_SCHEMA_VERSION,),
            )
            return conn

        try:
            self._conn = await asyncio.to_thread(_connect)
            logger.info("obslog.open", extra={"path": str(self._db_path)})
        except Exception:  # noqa: BLE001 — observability must not block boot
            logger.exception("obslog.open_failed", extra={"path": str(self._db_path)})
            self._conn = None
            return
        await self._handle_boot()

    async def close(self) -> None:
        if self._conn is None:
            return
        conn = self._conn
        self._conn = None
        try:
            await asyncio.to_thread(conn.close)
        except Exception:  # noqa: BLE001
            pass

    async def _handle_boot(self) -> None:
        """Read + clear the restart-cause flag written by restart-stack.sh,
        record the restart, and crash-finalize any orphan session_summary
        row (ended_utc NULL = the previous process died without teardown —
        the Stripe rule: the wide event exists even when the run dies)."""
        cause, detail = "crash", "no planned_restart.flag at boot"
        if self._flag_path is not None:
            try:
                if self._flag_path.exists():
                    raw = json.loads(self._flag_path.read_text(encoding="utf-8") or "{}")
                    cause = str(raw.get("cause") or "planned_rotation")
                    detail = f"flag at_utc={raw.get('at_utc')}"
                    self._flag_path.unlink()
            except (OSError, ValueError) as e:
                detail = f"flag unreadable: {e}"
        now = time.time()

        def _boot(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO restarts (ts_utc, component, cause, detail) VALUES (?, ?, ?, ?)",
                (now, self._component, cause, detail),
            )
            conn.execute(
                """
                UPDATE session_summary
                SET ended_utc = ?, lifetime_sec = ? - started_utc,
                    end_cause = ?, end_detail = COALESCE(end_detail, 'finalized at next boot')
                WHERE ended_utc IS NULL
                """,
                (now, now, cause if cause in ("planned_rotation", "operator", "watchdog") else "crash"),
            )

        await self._run(_boot, "boot")

    # ── writers ──────────────────────────────────────────────────────

    async def session_started(self, session_id: str, *, rotation_index: int | None = None) -> None:
        now = time.time()

        def _w(conn: sqlite3.Connection) -> None:
            prev = conn.execute(
                "SELECT session_id FROM session_summary WHERE session_id != ? ORDER BY started_utc DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            conn.execute(
                """
                INSERT OR REPLACE INTO session_summary
                    (session_id, previous_session, workflow_id, started_utc, rotation_index)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, prev[0] if prev else None, session_id, now, rotation_index),
            )
            conn.execute(
                "INSERT INTO events (ts_utc, session_id, component, event_type, attrs) VALUES (?, ?, ?, 'session.started', '{}')",
                (now, session_id, self._component),
            )

        await self._run(_w, "session_started")

    async def session_ended(
        self,
        session_id: str,
        *,
        end_reason: str | None,
        last_status: str | None,
        appends: int | None = None,
        bytes_pushed: int | None = None,
        speech_sec: float | None = None,
    ) -> None:
        now = time.time()
        cause = self._pending_end_cause.pop(session_id, None) or classify_end_cause(end_reason, last_status)

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE session_summary
                SET ended_utc = ?, lifetime_sec = ? - started_utc,
                    end_cause = ?, end_detail = ?,
                    appends = ?, bytes_pushed = ?, speech_sec = ?, last_status = ?
                WHERE session_id = ?
                """,
                (now, now, cause, end_reason, appends, bytes_pushed, speech_sec, last_status, session_id),
            )
            conn.execute(
                "INSERT INTO events (ts_utc, session_id, component, event_type, attrs) VALUES (?, ?, ?, 'session.ended', ?)",
                (now, session_id, self._component, json.dumps({"end_cause": cause, "end_reason": end_reason})),
            )

        await self._run(_w, "session_ended")

    async def record_segment(
        self,
        segment_id: str,
        session_id: str | None,
        *,
        accepted: bool,
        reject_reason: str | None = None,
        script_chars: int | None = None,
        marker_count: int | None = None,
        runway_before: float | None = None,
        runway_after: float | None = None,
        clock_source: str | None = None,
        buffered_bytes: int | None = None,
        append_latency_ms: float | None = None,
    ) -> None:
        now = time.time()

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT OR REPLACE INTO segments
                    (segment_id, session_id, pushed_utc, accepted, reject_reason, script_chars,
                     marker_count, runway_before, runway_after, clock_source, buffered_bytes,
                     append_latency_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    segment_id, session_id, now, 1 if accepted else 0, reject_reason,
                    script_chars, marker_count, runway_before, runway_after, clock_source, buffered_bytes,
                    append_latency_ms,
                ),
            )
            col = "segments_pushed" if accepted else "segments_rejected"
            conn.execute(
                f"UPDATE session_summary SET {col} = {col} + 1 WHERE session_id = ?",
                (session_id,),
            )

        await self._run(_w, "record_segment")

    async def record_segment_first_word(self, segment_id: str, *, at_wall_ms: float | None) -> None:
        """The word tracker heard this segment's first spoken word — the
        viewer-facing 'avatar started saying it' moment. Only sets the
        earliest value (recovery replays can re-report)."""
        t = (at_wall_ms / 1000.0) if at_wall_ms else time.time()

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE segments SET first_word_utc = ? WHERE segment_id = ? "
                "AND (first_word_utc IS NULL OR first_word_utc > ?)",
                (t, segment_id, t),
            )

        await self._run(_w, "record_segment_first_word")

    async def sample(self, kind: str, session_id: str | None, attrs: dict[str, Any]) -> None:
        """Flight-recorder write (player clock / runway / OBS / system).
        High-frequency relative to events — no per-sample event row."""
        now = time.time()

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO samples (ts_utc, session_id, kind, attrs) VALUES (?, ?, ?, ?)",
                (now, session_id, kind, json.dumps(attrs)),
            )

        await self._run(_w, "sample")

    async def prune_samples(self, *, keep_hours: float = 48.0) -> None:
        """Drop raw samples older than the flight-recorder window (minute
        rollups in minute_health carry the long-term signal)."""
        cutoff = time.time() - keep_hours * 3600.0

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM samples WHERE ts_utc < ?", (cutoff,))

        await self._run(_w, "prune_samples")

    async def event(
        self,
        event_type: str,
        *,
        severity: str = "info",
        session_id: str | None = None,
        segment_id: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()

        def _w(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO events (ts_utc, session_id, segment_id, component, event_type, severity, attrs) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, session_id, segment_id, self._component, event_type, severity, json.dumps(attrs or {})),
            )

        await self._run(_w, "event")

    # ── plumbing ─────────────────────────────────────────────────────

    async def _run(self, fn: Any, op: str) -> None:
        """Serialize + thread-off a write; swallow errors (throttled log)."""
        if self._conn is None:
            return
        try:
            async with self._lock:
                conn = self._conn
                if conn is None:
                    return
                await asyncio.to_thread(fn, conn)
        except Exception as e:  # noqa: BLE001 — fail-soft by contract
            now = time.monotonic()
            if now - self._last_error_log > 60.0:
                self._last_error_log = now
                logger.warning("obslog.write_failed", extra={"op": op, "error": str(e)[:200]})
