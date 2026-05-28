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
