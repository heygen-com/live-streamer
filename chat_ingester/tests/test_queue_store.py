"""SQLite queue store: enqueue, dedupe, pending count, concurrent reader."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from chat_ingester.queue_store import (
    EnqueueEvent,
    EnqueueRequest,
    QueueStore,
    SCHEMA_VERSION,
    retry_on_locked,
)


def _req(msg_id: str = "msg-1", repo: str = "foo/bar", user: str = "alice") -> EnqueueRequest:
    return EnqueueRequest(
        twitch_user=user,
        twitch_msg_id=msg_id,
        github_url=f"https://github.com/{repo}",
        github_repo=repo,
        ack_text=f"@{user} dropped {repo}, let's see what it claims.",
        ack_source="llm",
    )


def test_enqueue_creates_pending_row(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        result = store.enqueue(_req())
        assert result.accepted is True
        assert result.row_id is not None
        assert store.pending_count() == 1


def test_duplicate_msg_id_is_rejected(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue(_req(msg_id="msg-X"))
        # Same msg_id from same user — replay, must not double-insert.
        result = store.enqueue(_req(msg_id="msg-X"))
        assert result.accepted is False
        assert result.reason == "duplicate_msg_id"
        assert store.pending_count() == 1


def test_pending_count_excludes_fired_rows(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue(_req(msg_id="m1"))
        store.enqueue(_req(msg_id="m2", repo="baz/qux", user="bob"))
        # Simulate the showrunner marking one fired.
        assert store._conn is not None
        store._conn.execute(
            "UPDATE chat_requests SET status='fired', fired_at=datetime('now') WHERE twitch_msg_id='m1'"
        )
        store._conn.commit()
        assert store.pending_count() == 1


def test_schema_is_idempotent_across_reopens(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue(_req(msg_id="m1"))
    # Reopen and verify the row is still there.
    with QueueStore(db) as store:
        assert store.pending_count() == 1
        # And enqueuing more works.
        store.enqueue(_req(msg_id="m2", repo="baz/qux"))
        assert store.pending_count() == 2


def test_wal_mode_is_enabled(tmp_path) -> None:
    """WAL is load-bearing for the single-writer / single-reader pattern.
    If a future change accidentally drops the PRAGMA, this catches it."""
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        assert store._conn is not None
        cur = store._conn.execute("PRAGMA journal_mode")
        mode = cur.fetchone()[0]
        assert str(mode).lower() == "wal"


def test_schema_version_recorded(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue(_req(msg_id="m1"))
        assert store._conn is not None
        cur = store._conn.execute(
            "SELECT schema_version FROM chat_requests WHERE twitch_msg_id='m1'"
        )
        assert cur.fetchone()[0] == SCHEMA_VERSION


def test_concurrent_reader_sees_writes(tmp_path) -> None:
    """The whole point of WAL: a reader process can SELECT while the
    writer is mid-INSERT, no locking. Simulate by opening a second
    connection in a thread."""
    db = tmp_path / "q.sqlite"
    reader_counts: list[int] = []
    writer_done = threading.Event()

    def reader_loop() -> None:
        # Open a separate connection on the same file (mimics the
        # showrunner process). Poll pending_count until writer signals
        # done OR we hit a timeout.
        ro = sqlite3.connect(str(db))
        ro.execute("PRAGMA journal_mode=WAL")
        deadline = time.monotonic() + 5.0
        while not writer_done.is_set() and time.monotonic() < deadline:
            cur = ro.execute(
                "SELECT COUNT(*) FROM chat_requests WHERE status='pending'"
            )
            reader_counts.append(int(cur.fetchone()[0]))
            time.sleep(0.01)
        ro.close()

    with QueueStore(db) as store:
        # Need at least one schema-created row before the reader looks.
        store.enqueue(_req(msg_id="seed"))
        t = threading.Thread(target=reader_loop, daemon=True)
        t.start()
        # Write 10 more rows.
        for i in range(10):
            store.enqueue(_req(msg_id=f"m{i}", repo=f"u{i}/r{i}", user=f"user{i}"))
            time.sleep(0.005)
        writer_done.set()
        t.join(timeout=2.0)

    # Reader must have seen the count grow over time, not stayed at 1.
    assert reader_counts, "reader produced no samples"
    assert max(reader_counts) >= 5, (
        f"reader never saw writes propagate; samples: {reader_counts}"
    )


def test_retry_on_locked_recovers(tmp_path) -> None:
    """Synthetic OperationalError: locked is retried with backoff."""
    attempts: list[int] = []

    def flaky() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    result = retry_on_locked(flaky, attempts=5, backoff_sec=0.001)
    assert result == "ok"
    assert len(attempts) == 3


def test_retry_on_locked_reraises_non_lock_errors(tmp_path) -> None:
    def bad() -> str:
        raise sqlite3.OperationalError("table not found")

    with pytest.raises(sqlite3.OperationalError, match="table not found"):
        retry_on_locked(bad)


def test_retry_on_locked_gives_up_after_attempts(tmp_path) -> None:
    def stuck() -> str:
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        retry_on_locked(stuck, attempts=2, backoff_sec=0.001)


# ─── chat_events (unified URL + non-URL stream) ────────────────────────


def test_enqueue_event_creates_unconsumed_row_with_repo(tmp_path) -> None:
    """URL events carry github_url + github_repo so the reactor can spot
    them without re-parsing."""
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        result = store.enqueue_event(EnqueueEvent(
            twitch_user="alice",
            twitch_msg_id="m1",
            text="check out github.com/foo/bar",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        ))
        assert result.accepted is True
        assert result.row_id is not None
        assert store._conn is not None
        row = store._conn.execute(
            "SELECT text, github_url, github_repo, consumed_at FROM chat_events WHERE id = ?",
            (result.row_id,),
        ).fetchone()
        assert row[0] == "check out github.com/foo/bar"
        assert row[1] == "https://github.com/foo/bar"
        assert row[2] == "foo/bar"
        assert row[3] is None  # consumed_at NULL on insert


def test_enqueue_event_for_plain_chatter_leaves_repo_null(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        result = store.enqueue_event(EnqueueEvent(
            twitch_user="bob",
            twitch_msg_id="m2",
            text="this is so bad",
        ))
        assert result.accepted is True
        assert store._conn is not None
        row = store._conn.execute(
            "SELECT text, github_url, github_repo FROM chat_events WHERE id = ?",
            (result.row_id,),
        ).fetchone()
        assert row[0] == "this is so bad"
        assert row[1] is None
        assert row[2] is None


def test_enqueue_event_dedupe_by_msg_id(tmp_path) -> None:
    """Replays of the same msg_id (ingester restart) must not double-insert."""
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue_event(EnqueueEvent(
            twitch_user="alice", twitch_msg_id="m1", text="hi",
        ))
        result = store.enqueue_event(EnqueueEvent(
            twitch_user="alice", twitch_msg_id="m1", text="hi",
        ))
        assert result.accepted is False
        assert result.reason == "duplicate_msg_id"
        assert store._conn is not None
        row = store._conn.execute(
            "SELECT COUNT(*) FROM chat_events"
        ).fetchone()
        assert row[0] == 1


def test_chat_events_and_chat_requests_share_msg_id(tmp_path) -> None:
    """URL drops land in BOTH tables under the same twitch_msg_id, so a
    consumer can correlate the reactor's event with the episode picker's
    queue row."""
    db = tmp_path / "q.sqlite"
    with QueueStore(db) as store:
        store.enqueue_event(EnqueueEvent(
            twitch_user="alice",
            twitch_msg_id="msg-XYZ",
            text="github.com/foo/bar",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        ))
        store.enqueue(_req(msg_id="msg-XYZ"))
        assert store._conn is not None
        ev_count = store._conn.execute(
            "SELECT COUNT(*) FROM chat_events WHERE twitch_msg_id = ?",
            ("msg-XYZ",),
        ).fetchone()[0]
        req_count = store._conn.execute(
            "SELECT COUNT(*) FROM chat_requests WHERE twitch_msg_id = ?",
            ("msg-XYZ",),
        ).fetchone()[0]
        assert ev_count == 1
        assert req_count == 1
