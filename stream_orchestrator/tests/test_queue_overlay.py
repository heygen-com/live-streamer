"""Chat-queue OBS overlay — file contract + fail-safe data endpoint.

The queue overlay (queue.html) is the visible half of the chat-boss
feature: a transparent floating panel showing NOW ROASTING / UP NEXT,
fed by GET /overlay/chat_queue which reads the chat_ingester's SQLite
queue READ-ONLY.

Two things matter and are pinned here:
  1. The page ships with M1, polls the right endpoint, and renders
     chat-supplied text via safe DOM (no innerHTML) — usernames/repos
     come from Twitch chat, so an innerHTML path would be an injection
     vector.
  2. The data endpoint helper is FAIL-SAFE: a missing/empty/corrupt
     queue DB returns an empty queue, never raises. If it 500'd, the
     OBS browser source would show an error page on stream.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stream_orchestrator.http_server import _read_chat_queue_overlay


_QUEUE_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "queue.html"

_SCHEMA = """
CREATE TABLE chat_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, enqueued_at TEXT, twitch_user TEXT,
  twitch_msg_id TEXT UNIQUE, github_url TEXT, github_repo TEXT,
  ack_text TEXT, ack_source TEXT, status TEXT DEFAULT 'pending',
  fired_at TEXT, skip_reason TEXT, schema_version INTEGER DEFAULT 1);
"""


# ─── queue.html file contract ───────────────────────────────────────


@pytest.fixture(scope="module")
def queue_html() -> str:
    assert _QUEUE_HTML.is_file(), f"queue.html missing at {_QUEUE_HTML}"
    return _QUEUE_HTML.read_text(encoding="utf-8")


def test_queue_page_ships_with_m1(queue_html: str) -> None:
    # The queue panel carries no title/brand of its own — the show name
    # lives in the ticker/nav bar, so the panel just shows its two
    # section labels (no repeated branding, no icon to crowd the corner).
    assert "Now Roasting" in queue_html
    assert "Up Next" in queue_html


def test_queue_page_polls_the_data_endpoint(queue_html: str) -> None:
    """The overlay's only data source. Renaming the endpoint without
    updating both sides silently empties the panel."""
    assert '"/overlay/chat_queue"' in queue_html


def test_queue_page_renders_via_safe_dom_not_innerhtml(queue_html: str) -> None:
    """Usernames + repos are chat-supplied. Rendering must use
    createElement + textContent (and replaceChildren to swap rows),
    never innerHTML — otherwise a crafted chat name could inject markup
    into the OBS overlay."""
    assert ".textContent" in queue_html
    assert "replaceChildren" in queue_html
    assert ".innerHTML" not in queue_html


def test_queue_page_hides_when_empty(queue_html: str) -> None:
    """An empty queue must hide the whole panel so the autonomous show
    doesn't carry a dead 'queue' card when no one's submitted."""
    assert "hasContent" in queue_html


# ─── ticker.html file contract ──────────────────────────────────────


_TICKER_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "ticker.html"


@pytest.fixture(scope="module")
def ticker_html() -> str:
    assert _TICKER_HTML.is_file(), f"ticker.html missing at {_TICKER_HTML}"
    return _TICKER_HTML.read_text(encoding="utf-8")


def test_ticker_ships_with_brand_and_cta(ticker_html: str) -> None:
    assert "Repo Roast Court" in ticker_html
    assert "HeyGen" in ticker_html
    assert "TAGLINES" in ticker_html  # editable copy array


def test_ticker_rotates_taglines_via_textcontent(ticker_html: str) -> None:
    """Rotating copy must use textContent, never innerHTML — the bar is
    static brand copy but we pin the safe path so a future edit that
    pulls dynamic text can't introduce an injection."""
    assert ".textContent" in ticker_html
    assert ".innerHTML" not in ticker_html


# ─── _read_chat_queue_overlay: fail-safe data endpoint ──────────────


def _seed(db_path: Path, rows: list[dict]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_SCHEMA)
    for r in rows:
        conn.execute(
            "INSERT INTO chat_requests (enqueued_at,twitch_user,twitch_msg_id,"
            "github_url,github_repo,ack_text,ack_source,status,fired_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (r["eq"], r["user"], r["msg"], f"https://github.com/{r['repo']}",
             r["repo"], "ack", "template", r["status"], r.get("fired")),
        )
    conn.commit()
    conn.close()


def test_missing_db_returns_empty(tmp_path) -> None:
    result = _read_chat_queue_overlay(str(tmp_path / "nope.sqlite"))
    assert result == {"now_roasting": None, "up_next": [], "queue_depth": 0}


def test_no_table_returns_empty(tmp_path) -> None:
    db = tmp_path / "notable.sqlite"
    sqlite3.connect(str(db)).close()  # empty file, no schema
    result = _read_chat_queue_overlay(str(db))
    assert result["now_roasting"] is None
    assert result["up_next"] == []


def test_empty_rows_returns_empty(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    _seed(db, [])
    result = _read_chat_queue_overlay(str(db))
    assert result["queue_depth"] == 0


def test_seeded_queue_shape(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    _seed(db, [
        {"eq": "2026-05-27T10:00:00Z", "user": "kevin", "msg": "m1",
         "repo": "facebook/react", "status": "fired", "fired": "2026-05-27T10:05:00Z"},
        {"eq": "2026-05-27T10:06:00Z", "user": "alex", "msg": "m2",
         "repo": "vercel/next.js", "status": "pending"},
        {"eq": "2026-05-27T10:07:00Z", "user": "sam", "msg": "m3",
         "repo": "django/django", "status": "pending"},
    ])
    result = _read_chat_queue_overlay(str(db))
    # now_roasting = most recently fired
    assert result["now_roasting"] == {"user": "kevin", "repo": "facebook/react"}
    # up_next = pending, FIFO by enqueued_at
    assert result["up_next"] == [
        {"user": "alex", "repo": "vercel/next.js"},
        {"user": "sam", "repo": "django/django"},
    ]
    assert result["queue_depth"] == 3


def test_most_recent_fired_wins_for_now_roasting(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    _seed(db, [
        {"eq": "2026-05-27T10:00:00Z", "user": "old", "msg": "m1",
         "repo": "a/old", "status": "fired", "fired": "2026-05-27T10:01:00Z"},
        {"eq": "2026-05-27T10:02:00Z", "user": "new", "msg": "m2",
         "repo": "b/new", "status": "fired", "fired": "2026-05-27T10:09:00Z"},
    ])
    result = _read_chat_queue_overlay(str(db))
    assert result["now_roasting"]["repo"] == "b/new"


def test_skipped_and_failed_rows_excluded(tmp_path) -> None:
    db = tmp_path / "q.sqlite"
    _seed(db, [
        {"eq": "2026-05-27T10:00:00Z", "user": "a", "msg": "m1",
         "repo": "x/skipped", "status": "skipped"},
        {"eq": "2026-05-27T10:01:00Z", "user": "b", "msg": "m2",
         "repo": "x/failed", "status": "failed"},
        {"eq": "2026-05-27T10:02:00Z", "user": "c", "msg": "m3",
         "repo": "x/pending", "status": "pending"},
    ])
    result = _read_chat_queue_overlay(str(db))
    assert result["now_roasting"] is None  # no fired rows
    assert result["up_next"] == [{"user": "c", "repo": "x/pending"}]


# ─── Plan 11 (2026-05-29) — now_roasting precedence over chat_requests ────
#
# Bug: the overlay used to compute now_roasting from chat_requests'
# most-recently-fired row. That signal is stale for seed/trending
# episodes (it kept showing yesterday's chat URL while the avatar
# was actually on a fresh seed). Plan 11 lets the showrunner publish
# a separate JSON snapshot that takes precedence.


import json as _json  # noqa: E402
import os as _os  # noqa: E402
import time as _time  # noqa: E402


def _publish_now(path, *, repo_url: str, submitter: str | None = None, repo_slug: str = "") -> None:
    """Mimics the showrunner's atomic publish (without importing
    showrunner from the orchestrator suite — keeps the modules
    decoupled at test scope)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "repo_url": repo_url,
        "repo_slug": repo_slug,
        "submitter": submitter,
        "started_at": "2026-05-29T09:42:28+00:00",
    }
    path.write_text(_json.dumps(payload), encoding="utf-8")


def test_published_snapshot_overrides_chat_queue_fired(tmp_path) -> None:
    """Reproduces the live bug: chat_requests has a fired row (an old
    chat URL), but the show is currently on a seed/trending episode.
    The published snapshot must win."""
    db = tmp_path / "q.sqlite"
    _seed(db, [
        # Old chat-driven episode that fired hours ago.
        {"eq": "2026-05-27T09:00:00Z", "user": "stale_user", "msg": "old",
         "repo": "stale/chat-pick", "status": "fired", "fired": "2026-05-27T09:01:00Z"},
    ])
    snap = tmp_path / "now_roasting.json"
    _publish_now(snap, repo_url="https://github.com/astral-sh/ruff", repo_slug="astral-sh/ruff")
    result = _read_chat_queue_overlay(str(db), now_roasting_state_path=str(snap))
    # Published snapshot wins — overlay shows the actual current episode.
    assert result["now_roasting"] == {"user": None, "repo": "astral-sh/ruff"}


def test_published_snapshot_with_submitter_preserves_user(tmp_path) -> None:
    """Chat-driven episode: published snapshot includes submitter, the
    overlay still shows '@user's pick'."""
    db = tmp_path / "q.sqlite"
    _seed(db, [])
    snap = tmp_path / "now_roasting.json"
    _publish_now(
        snap,
        repo_url="https://github.com/heygen-com/hyperframes",
        repo_slug="heygen-com/hyperframes",
        submitter="heyular",
    )
    result = _read_chat_queue_overlay(str(db), now_roasting_state_path=str(snap))
    assert result["now_roasting"] == {"user": "heyular", "repo": "heygen-com/hyperframes"}


def test_stale_published_snapshot_falls_back_to_chat_queue(tmp_path) -> None:
    """If the show stopped a long time ago the snapshot is stale — the
    overlay falls back to the chat-queue fired-row heuristic so a
    stuck file doesn't leave the wrong repo on screen forever."""
    db = tmp_path / "q.sqlite"
    _seed(db, [
        {"eq": "2026-05-27T10:00:00Z", "user": "alice", "msg": "m1",
         "repo": "a/b", "status": "fired", "fired": "2026-05-27T10:05:00Z"},
    ])
    snap = tmp_path / "now_roasting.json"
    _publish_now(snap, repo_url="https://github.com/old/episode", repo_slug="old/episode")
    # Backdate the snapshot's mtime so it looks ancient.
    ancient = _time.time() - 7200.0
    _os.utime(snap, (ancient, ancient))
    result = _read_chat_queue_overlay(str(db), now_roasting_state_path=str(snap))
    # Snapshot was stale — fall back to chat_requests fired row.
    assert result["now_roasting"] == {"user": "alice", "repo": "a/b"}


def test_missing_published_snapshot_falls_back_to_chat_queue(tmp_path) -> None:
    """Backwards-compat: a deployment without the publish file behaves
    exactly like the pre-Plan-11 code path."""
    db = tmp_path / "q.sqlite"
    _seed(db, [
        {"eq": "2026-05-27T10:00:00Z", "user": "alice", "msg": "m1",
         "repo": "a/b", "status": "fired", "fired": "2026-05-27T10:05:00Z"},
    ])
    # Don't publish anything — path points at a non-existent file.
    snap_path = tmp_path / "never_created.json"
    result = _read_chat_queue_overlay(str(db), now_roasting_state_path=str(snap_path))
    assert result["now_roasting"] == {"user": "alice", "repo": "a/b"}


def test_published_snapshot_returns_with_only_up_next_when_db_missing(tmp_path) -> None:
    """No chat queue DB at all + a fresh published snapshot. The
    overlay should still surface now_roasting from the snapshot."""
    snap = tmp_path / "now_roasting.json"
    _publish_now(snap, repo_url="https://github.com/astral-sh/ruff", repo_slug="astral-sh/ruff")
    result = _read_chat_queue_overlay(
        str(tmp_path / "no_db_here.sqlite"),
        now_roasting_state_path=str(snap),
    )
    assert result["now_roasting"] == {"user": None, "repo": "astral-sh/ruff"}
    assert result["up_next"] == []
    assert result["queue_depth"] == 1


def test_overlay_derives_repo_slug_from_url_when_published_slug_empty(tmp_path) -> None:
    """If the publisher omitted repo_slug, the overlay computes it
    from the URL (strips the github.com/ prefix). Keeps display
    short and readable."""
    db = tmp_path / "q.sqlite"
    _seed(db, [])
    snap = tmp_path / "now_roasting.json"
    _publish_now(snap, repo_url="https://github.com/foo/bar")
    result = _read_chat_queue_overlay(str(db), now_roasting_state_path=str(snap))
    assert result["now_roasting"]["repo"] == "foo/bar"
