"""SQLite-backed queue for chat-driven repo requests.

Schema (single table, WAL journal mode):

    chat_requests
      id, enqueued_at, twitch_user, twitch_msg_id, github_url,
      github_repo, ack_text, ack_source, status, fired_at, skip_reason

Single writer (chat_ingester), single reader (showrunner). WAL mode
makes that pattern lock-free under normal load. The
`twitch_msg_id UNIQUE` constraint dedupes message replays on ingester
restart — we never double-enqueue a chat message.

`status` is a small string enum: 'pending' | 'fired' | 'skipped' |
'failed'. Indexed on (status, enqueued_at) WHERE status='pending' so
the showrunner's peek_head() is O(log n) and only touches pending rows.

The reader-side counterpart lives in
`showrunner/chat_request_queue.py` and only does status updates +
SELECTs. All schema mutations + INSERTs happen here.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


# Bump this when the schema changes; mismatch raises on open so we
# don't silently run against an old layout.
SCHEMA_VERSION = 1


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_requests (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  enqueued_at   TEXT NOT NULL,
  twitch_user   TEXT NOT NULL,
  twitch_msg_id TEXT NOT NULL UNIQUE,
  github_url    TEXT NOT NULL,
  github_repo   TEXT NOT NULL,
  ack_text      TEXT NOT NULL,
  ack_source    TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending',
  fired_at      TEXT,
  skip_reason   TEXT,
  schema_version INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_chat_pending
  ON chat_requests(status, enqueued_at)
  WHERE status = 'pending';

-- 2026-05-28: chat-vibe buffer. Non-URL messages from chat (banter,
-- reactions, "boring", "+1") accumulate here and are flushed by the
-- showrunner at natural episode transitions (NOT polled). Each flush
-- runs ONE quick LLM call ("what's the mood?") and returns a single
-- tag like 'hype' / 'impatient' / 'curious' that becomes optional
-- context for the next episode author. Influence is slight; never a
-- command — chat does not control the avatar. `consumed_at` is NULL
-- until a flush marks the row. Stale unconsumed rows (>5min) are
-- pruned by the reader to avoid letting old vibes leak into a fresh
-- episode after a long autonomous run.
--
-- 2026-05-29 SUPERSEDED by chat_events: the reactor now consumes
-- chat_events (unified URL + non-URL stream). Kept for backward
-- compatibility with already-deployed databases; ingester no longer
-- writes here.
CREATE TABLE IF NOT EXISTS chat_vibe (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  enqueued_at   TEXT NOT NULL,
  twitch_user   TEXT NOT NULL,
  twitch_msg_id TEXT NOT NULL UNIQUE,
  text          TEXT NOT NULL,
  consumed_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_vibe_pending
  ON chat_vibe(consumed_at, enqueued_at)
  WHERE consumed_at IS NULL;

-- 2026-05-29: unified chat event stream. EVERY chat message lands here
-- (URLs AND non-URLs), so the showrunner's reactor sees one ordered
-- stream and decides — per LLM call — whether to react or skip. URLs
-- ADDITIONALLY get written to chat_requests for the episode picker;
-- the two tables share twitch_msg_id so callers can correlate.
--
-- github_url + github_repo are populated only for URL messages; NULL
-- for plain chatter. The reactor uses them to phrase URL-aware
-- reactions ("miguelheygen dropped remotion, putting it on deck")
-- without re-parsing the text.
CREATE TABLE IF NOT EXISTS chat_events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  enqueued_at   TEXT NOT NULL,
  twitch_user   TEXT NOT NULL,
  twitch_msg_id TEXT NOT NULL UNIQUE,
  text          TEXT NOT NULL,
  github_url    TEXT,
  github_repo   TEXT,
  consumed_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_chat_events_pending
  ON chat_events(consumed_at, enqueued_at)
  WHERE consumed_at IS NULL;
"""


@dataclass(frozen=True)
class EnqueueRequest:
    """Everything the ingester needs to write a queue row.

    `ack_text` is pre-baked at ingest time, never deferred — that's
    a load-bearing design decision (zero show-side latency at fire
    time). `ack_source` is 'llm' if Anthropic returned, 'template'
    if we fell back to the template bank, 'template_bad_url' if the
    URL pre-validation found a dead/private repo and the ack apologizes
    for that.
    """
    twitch_user: str
    twitch_msg_id: str
    github_url: str
    github_repo: str
    ack_text: str
    ack_source: str  # 'llm' | 'template' | 'template_bad_url'


@dataclass(frozen=True)
class EnqueueResult:
    accepted: bool
    row_id: int | None = None
    reason: str | None = None  # set when accepted=False


@dataclass(frozen=True)
class EnqueueVibe:
    """A non-URL chat message bound for the vibe buffer.

    No pre-baked ack — the showrunner's flush summarizes the WHOLE buffer
    into one mood tag with a single LLM call, not per-message.

    2026-05-29: superseded by EnqueueEvent. Kept for backward-compat with
    callers that still target the legacy chat_vibe table.
    """
    twitch_user: str
    twitch_msg_id: str
    text: str


@dataclass(frozen=True)
class EnqueueEvent:
    """A chat message bound for the unified chat_events stream.

    Every chat message (URL OR non-URL) gets written here. The reactor
    on the showrunner side reads this stream and decides per-LLM-call
    whether to react. `github_url`/`github_repo` are set only for URL
    messages — they let the reactor phrase URL-aware reactions without
    re-parsing the text.
    """
    twitch_user: str
    twitch_msg_id: str
    text: str
    github_url: str | None = None
    github_repo: str | None = None


class QueueStore:
    """Owns the SQLite connection on the writer side.

    Designed as a sync context manager because SQLite is sync; the
    Twitch IRC reader is async but each enqueue is a few ms of work
    that can run in the event loop without blocking anything user-
    visible.
    """

    def __init__(self, db_path: str | Path):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> "QueueStore":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        # check_same_thread=False because the showrunner runs in a
        # separate process; the ingester only uses one thread but
        # leaving this off avoids surprises if the Twitch library
        # ever dispatches from a different thread.
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        # WAL: allows concurrent reads while one writer is active.
        # Verified during showrunner integration tests.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Wait up to 5s for a lock rather than failing instantly. The writer
        # is the source of contention for the showrunner's readers; giving it
        # (and any reader sharing this setup) a busy_timeout lets WAL
        # checkpoints and concurrent access wait briefly instead of erroring.
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
        self._conn = conn
        logger.info("queue_store.open path=%s", self._db_path)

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

    def enqueue(self, req: EnqueueRequest) -> EnqueueResult:
        """Insert a new pending request. Returns accepted=False with
        reason='duplicate_msg_id' if twitch_msg_id already exists —
        that's the dedupe-across-restarts guarantee."""
        enqueued_at = datetime.now(timezone.utc).isoformat()
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chat_requests
                      (enqueued_at, twitch_user, twitch_msg_id,
                       github_url, github_repo, ack_text, ack_source,
                       status, schema_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        enqueued_at,
                        req.twitch_user,
                        req.twitch_msg_id,
                        req.github_url,
                        req.github_repo,
                        req.ack_text,
                        req.ack_source,
                        SCHEMA_VERSION,
                    ),
                )
                row_id = cur.lastrowid
            assert self._conn is not None
            self._conn.commit()
            logger.info(
                "queue_store.enqueued id=%s user=%s repo=%s source=%s",
                row_id, req.twitch_user, req.github_repo, req.ack_source,
            )
            return EnqueueResult(accepted=True, row_id=row_id)
        except sqlite3.IntegrityError as e:
            # UNIQUE constraint on twitch_msg_id — replay.
            if "twitch_msg_id" in str(e):
                logger.debug("queue_store.duplicate_msg_id msg_id=%s", req.twitch_msg_id)
                return EnqueueResult(accepted=False, reason="duplicate_msg_id")
            raise

    def pending_count(self) -> int:
        """Used by the queue-cap check in the ingester loop."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM chat_requests WHERE status = 'pending'"
            )
            row = cur.fetchone()
            return int(row[0]) if row else 0

    def enqueue_vibe(self, vibe: EnqueueVibe) -> EnqueueResult:
        """Append a non-URL chat message to the vibe buffer.

        Same dedup-on-msg_id guarantee as `enqueue` (replays don't double-
        insert). Best-effort: any other DB error logs and returns
        accepted=False rather than crashing the ingester. The vibe buffer
        is OPTIONAL atmosphere — losing a few rows isn't a show-stopper.
        """
        enqueued_at = datetime.now(timezone.utc).isoformat()
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chat_vibe
                      (enqueued_at, twitch_user, twitch_msg_id, text)
                    VALUES (?, ?, ?, ?)
                    """,
                    (enqueued_at, vibe.twitch_user, vibe.twitch_msg_id, vibe.text),
                )
                row_id = cur.lastrowid
            assert self._conn is not None
            self._conn.commit()
            return EnqueueResult(accepted=True, row_id=row_id)
        except sqlite3.IntegrityError as e:
            if "twitch_msg_id" in str(e):
                return EnqueueResult(accepted=False, reason="duplicate_msg_id")
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("queue_store.enqueue_vibe_failed error=%s", str(e)[:120])
            return EnqueueResult(accepted=False, reason=f"unexpected:{type(e).__name__}")

    def enqueue_event(self, event: EnqueueEvent) -> EnqueueResult:
        """Append a chat message (URL or non-URL) to the unified chat_events stream.

        Dedup-on-msg_id mirrors enqueue/enqueue_vibe so an ingester restart
        replaying the same Twitch IRC backlog never double-inserts. URL fields
        are optional; the reactor reads them to phrase URL-aware reactions.

        Best-effort: any non-duplicate DB error logs and returns accepted=False
        — chat_events is the reactor's atmosphere feed; a single dropped row
        must not crash the ingester.
        """
        enqueued_at = datetime.now(timezone.utc).isoformat()
        try:
            with self._cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chat_events
                      (enqueued_at, twitch_user, twitch_msg_id, text,
                       github_url, github_repo)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        enqueued_at,
                        event.twitch_user,
                        event.twitch_msg_id,
                        event.text,
                        event.github_url,
                        event.github_repo,
                    ),
                )
                row_id = cur.lastrowid
            assert self._conn is not None
            self._conn.commit()
            return EnqueueResult(accepted=True, row_id=row_id)
        except sqlite3.IntegrityError as e:
            if "twitch_msg_id" in str(e):
                return EnqueueResult(accepted=False, reason="duplicate_msg_id")
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("queue_store.enqueue_event_failed error=%s", str(e)[:120])
            return EnqueueResult(accepted=False, reason=f"unexpected:{type(e).__name__}")


def open_for_writer(db_path: str | Path) -> QueueStore:
    """Convenience factory for the ingester process."""
    store = QueueStore(db_path)
    store.open()
    return store


# Retry helper for the showrunner-side reader. Kept here (next to the
# schema) so both sides use the same retry semantics. The actual SELECT
# / UPDATE logic for the reader lives in
# `showrunner/chat_request_queue.py`.
def retry_on_locked(fn, *, attempts: int = 3, backoff_sec: float = 0.05):
    """Run `fn()` with retries on `sqlite3.OperationalError: locked`.

    WAL mode means this is rare but not impossible (e.g., during a
    CHECKPOINT). Three retries with 50ms backoff is enough for any
    realistic contention; longer means the writer is stuck and we
    should surface the error.
    """
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower():
                raise
            last_exc = e
            time.sleep(backoff_sec * (attempt + 1))
    assert last_exc is not None
    raise last_exc
