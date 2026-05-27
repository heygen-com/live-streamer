"""Showrunner-side reader for chat_ingester's SQLite queue.

These tests pin the schema and behavior the autonomous_loop depends on.
We re-create the schema here (rather than importing chat_ingester's
queue_store) so the showrunner remains testable without the
chat_ingester package installed.
"""

from __future__ import annotations

import sqlite3

import pytest

from showrunner.chat_request_queue import ChatRequest, ChatRequestQueue


_SCHEMA_SQL = """
CREATE TABLE chat_requests (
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
"""


def _seed(db_path, rows: list[dict]) -> None:
    """Insert pending rows directly via sqlite3, mimicking the ingester."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA_SQL)
    for r in rows:
        conn.execute(
            """
            INSERT INTO chat_requests
              (enqueued_at, twitch_user, twitch_msg_id, github_url,
               github_repo, ack_text, ack_source, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                r["enqueued_at"],
                r["twitch_user"],
                r["twitch_msg_id"],
                r["github_url"],
                r["github_repo"],
                r["ack_text"],
                r["ack_source"],
            ),
        )
    conn.commit()
    conn.close()


def test_peek_head_returns_none_when_no_schema_yet(tmp_path) -> None:
    """Showrunner starts BEFORE the ingester — must not crash, must
    return None so the autonomous loop falls through to normal behavior."""
    db = tmp_path / "chat_queue.sqlite"
    with ChatRequestQueue(db) as q:
        assert q.peek_head() is None


def test_peek_head_returns_oldest_pending(tmp_path) -> None:
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [
        {
            "enqueued_at": "2026-05-26T10:00:00Z",
            "twitch_user": "alice",
            "twitch_msg_id": "msg-1",
            "github_url": "https://github.com/foo/bar",
            "github_repo": "foo/bar",
            "ack_text": "alice dropped foo/bar. Camera's heading over.",
            "ack_source": "llm",
        },
        {
            "enqueued_at": "2026-05-26T10:01:00Z",
            "twitch_user": "bob",
            "twitch_msg_id": "msg-2",
            "github_url": "https://github.com/baz/qux",
            "github_repo": "baz/qux",
            "ack_text": "bob suggests baz/qux. Let's see the receipts.",
            "ack_source": "template",
        },
    ])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
    assert head is not None
    assert head.twitch_user == "alice"
    assert head.github_repo == "foo/bar"
    assert head.ack_source == "llm"


def test_peek_head_is_pure_until_marked(tmp_path) -> None:
    """Same row should be returned by repeated peeks until something
    transitions it out of 'pending'."""
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [{
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": "alice",
        "twitch_msg_id": "msg-1",
        "github_url": "https://github.com/foo/bar",
        "github_repo": "foo/bar",
        "ack_text": "ack",
        "ack_source": "llm",
    }])
    with ChatRequestQueue(db) as q:
        first = q.peek_head()
        second = q.peek_head()
        assert first is not None and second is not None
        assert first.id == second.id


def test_mark_fired_advances_to_next_pending(tmp_path) -> None:
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [
        {
            "enqueued_at": "2026-05-26T10:00:00Z",
            "twitch_user": "alice", "twitch_msg_id": "msg-1",
            "github_url": "https://github.com/foo/bar", "github_repo": "foo/bar",
            "ack_text": "ack1", "ack_source": "llm",
        },
        {
            "enqueued_at": "2026-05-26T10:01:00Z",
            "twitch_user": "bob", "twitch_msg_id": "msg-2",
            "github_url": "https://github.com/baz/qux", "github_repo": "baz/qux",
            "ack_text": "ack2", "ack_source": "template",
        },
    ])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
        assert head is not None and head.twitch_user == "alice"
        q.mark_fired(head.id)
        next_head = q.peek_head()
        assert next_head is not None
        assert next_head.twitch_user == "bob"


def test_mark_fired_is_idempotent(tmp_path) -> None:
    """Double-mark on the same id must not corrupt state."""
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [{
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": "alice", "twitch_msg_id": "msg-1",
        "github_url": "https://github.com/foo/bar", "github_repo": "foo/bar",
        "ack_text": "ack", "ack_source": "llm",
    }])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
        assert head is not None
        q.mark_fired(head.id)
        q.mark_fired(head.id)  # second call — no-op
        # Verify row state is consistent
        assert q._conn is not None
        cur = q._conn.execute(
            "SELECT status, fired_at FROM chat_requests WHERE id=?",
            (head.id,),
        )
        row = cur.fetchone()
        assert row[0] == "fired"
        assert row[1] is not None  # fired_at set on first call


def test_mark_skipped_records_reason(tmp_path) -> None:
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [{
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": "alice", "twitch_msg_id": "msg-1",
        "github_url": "https://github.com/foo/bar", "github_repo": "foo/bar",
        "ack_text": "ack", "ack_source": "llm",
    }])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
        assert head is not None
        q.mark_skipped(head.id, "host_locked")
        # Row should not appear in subsequent peeks
        assert q.peek_head() is None
        # Reason is recorded
        assert q._conn is not None
        cur = q._conn.execute(
            "SELECT status, skip_reason FROM chat_requests WHERE id=?",
            (head.id,),
        )
        status, reason = cur.fetchone()
        assert status == "skipped"
        assert reason == "host_locked"


def test_mark_failed_records_reason(tmp_path) -> None:
    """A fired row that downstream-failed must still be recorded — no
    replay attempt because the avatar already spoke."""
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [{
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": "alice", "twitch_msg_id": "msg-1",
        "github_url": "https://github.com/foo/bar", "github_repo": "foo/bar",
        "ack_text": "ack", "ack_source": "llm",
    }])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
        assert head is not None
        q.mark_fired(head.id)
        q.mark_failed(head.id, "browser_crashed_mid_navigate")
        assert q._conn is not None
        cur = q._conn.execute(
            "SELECT status, skip_reason FROM chat_requests WHERE id=?",
            (head.id,),
        )
        status, reason = cur.fetchone()
        assert status == "failed"
        assert reason == "browser_crashed_mid_navigate"


def test_empty_queue_returns_none(tmp_path) -> None:
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [])
    with ChatRequestQueue(db) as q:
        assert q.peek_head() is None


def test_only_fired_rows_returns_none(tmp_path) -> None:
    """If every row was fired or skipped, peek returns None (no pending)."""
    db = tmp_path / "chat_queue.sqlite"
    _seed(db, [{
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": "alice", "twitch_msg_id": "msg-1",
        "github_url": "https://github.com/foo/bar", "github_repo": "foo/bar",
        "ack_text": "ack", "ack_source": "llm",
    }])
    with ChatRequestQueue(db) as q:
        head = q.peek_head()
        assert head is not None
        q.mark_fired(head.id)
        assert q.peek_head() is None


def test_chat_request_dataclass_fields() -> None:
    req = ChatRequest(
        id=1,
        twitch_user="alice",
        twitch_msg_id="msg-1",
        github_url="https://github.com/foo/bar",
        github_repo="foo/bar",
        ack_text="ack",
        ack_source="llm",
    )
    assert req.id == 1
    assert req.github_repo == "foo/bar"
