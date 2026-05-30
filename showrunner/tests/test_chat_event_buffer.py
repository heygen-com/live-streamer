"""ChatEventBuffer reader (showrunner side) over the unified chat_events stream."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from showrunner.chat_request_queue import ChatEvent, ChatEventBuffer


_INGESTER_SCHEMA = """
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


def _bootstrap_db(tmp_path: Path) -> Path:
    """Open a fresh DB with the same schema the chat_ingester creates."""
    db = tmp_path / "queue.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(_INGESTER_SCHEMA)
    conn.commit()
    conn.close()
    return db


def _insert(
    db: Path,
    *,
    text: str,
    user: str = "alice",
    msg_id: str = "msg-1",
    github_url: str | None = None,
    github_repo: str | None = None,
    enqueued_at: str | None = None,
) -> int:
    when = enqueued_at or datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db))
    cur = conn.execute(
        """
        INSERT INTO chat_events
          (enqueued_at, twitch_user, twitch_msg_id, text,
           github_url, github_repo)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (when, user, msg_id, text, github_url, github_repo),
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()
    assert row_id is not None
    return row_id


def test_flush_pending_returns_empty_when_table_missing(tmp_path: Path) -> None:
    """Showrunner runs without the ingester having ever started → flush
    must return [] cleanly, not raise."""
    db = tmp_path / "missing.sqlite"
    with ChatEventBuffer(db) as buf:
        out = buf.flush_pending()
    assert out == []


def test_flush_returns_unconsumed_url_event_with_repo_fields(tmp_path: Path) -> None:
    db = _bootstrap_db(tmp_path)
    _insert(
        db, text="check github.com/foo/bar", user="alice", msg_id="m1",
        github_url="https://github.com/foo/bar", github_repo="foo/bar",
    )
    with ChatEventBuffer(db) as buf:
        out = buf.flush_pending()
    assert len(out) == 1
    assert isinstance(out[0], ChatEvent)
    assert out[0].twitch_user == "alice"
    assert out[0].text == "check github.com/foo/bar"
    assert out[0].github_url == "https://github.com/foo/bar"
    assert out[0].github_repo == "foo/bar"


def test_flush_returns_non_url_event_with_null_repo_fields(tmp_path: Path) -> None:
    db = _bootstrap_db(tmp_path)
    _insert(db, text="this is bad", user="bob", msg_id="m1")
    with ChatEventBuffer(db) as buf:
        out = buf.flush_pending()
    assert len(out) == 1
    assert out[0].github_url is None
    assert out[0].github_repo is None


def test_flush_orders_by_enqueued_then_id(tmp_path: Path) -> None:
    db = _bootstrap_db(tmp_path)
    earlier = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    later = datetime.now(timezone.utc).isoformat()
    _insert(db, text="newer", user="alice", msg_id="m2", enqueued_at=later)
    _insert(db, text="older", user="bob", msg_id="m1", enqueued_at=earlier)
    with ChatEventBuffer(db) as buf:
        out = buf.flush_pending()
    assert [e.text for e in out] == ["older", "newer"]


def test_mark_consumed_idempotent(tmp_path: Path) -> None:
    db = _bootstrap_db(tmp_path)
    rid = _insert(db, text="hi", user="alice", msg_id="m1")
    with ChatEventBuffer(db) as buf:
        buf.mark_consumed([rid])
        # Second call must be a no-op (already consumed).
        buf.mark_consumed([rid])
        assert buf.flush_pending() == []


def test_flush_prunes_stale_unconsumed_rows(tmp_path: Path) -> None:
    """Stale rows older than the TTL must be deleted, not surfaced."""
    db = _bootstrap_db(tmp_path)
    long_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    _insert(db, text="ancient", user="alice", msg_id="m_old", enqueued_at=long_ago)
    _insert(db, text="fresh", user="bob", msg_id="m_new")
    with ChatEventBuffer(db) as buf:
        out = buf.flush_pending(stale_ttl_sec=60)
    assert [e.text for e in out] == ["fresh"]
    # The stale row was DELETED, not just hidden.
    conn = sqlite3.connect(str(db))
    remaining = conn.execute(
        "SELECT COUNT(*) FROM chat_events WHERE twitch_msg_id = ?",
        ("m_old",),
    ).fetchone()[0]
    conn.close()
    assert remaining == 0


def test_mark_consumed_only_affects_listed_ids(tmp_path: Path) -> None:
    db = _bootstrap_db(tmp_path)
    r1 = _insert(db, text="a", user="alice", msg_id="m1")
    r2 = _insert(db, text="b", user="bob", msg_id="m2")
    with ChatEventBuffer(db) as buf:
        buf.mark_consumed([r1])
        remaining = buf.flush_pending()
    assert len(remaining) == 1
    assert remaining[0].id == r2


def test_flush_pending_handles_empty_ids_list(tmp_path: Path) -> None:
    """mark_consumed with an empty list is a no-op — common in the
    'no events this tick' path."""
    db = _bootstrap_db(tmp_path)
    with ChatEventBuffer(db) as buf:
        buf.mark_consumed([])
