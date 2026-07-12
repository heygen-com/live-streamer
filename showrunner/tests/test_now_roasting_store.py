"""Tests for the now_roasting cross-process publish/read.

Mirrors the patterns from test_anti_repeat_store.py — atomic JSON
round-trip + fail-safe load + freshness TTL via file mtime.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from showrunner.now_roasting_store import (
    DEFAULT_MAX_AGE_SEC,
    NowRoasting,
    publish_now_roasting,
    read_now_roasting,
)


def test_publish_then_read_round_trips(tmp_path) -> None:
    path = tmp_path / "now_roasting.json"
    assert publish_now_roasting(
        path,
        repo_url="https://github.com/astral-sh/ruff",
        submitter=None,
        repo_slug="astral-sh/ruff",
    ) is True
    snap = read_now_roasting(path)
    assert snap is not None
    assert snap.repo_url == "https://github.com/astral-sh/ruff"
    assert snap.repo_slug == "astral-sh/ruff"
    assert snap.submitter is None
    # started_at is a timestamp — non-empty ISO string
    assert "T" in snap.started_at


def test_publish_with_submitter_preserves_user(tmp_path) -> None:
    """Chat-driven episodes carry a submitter twitch_user. The overlay
    shows '@user's pick' only when this field is non-empty."""
    path = tmp_path / "now_roasting.json"
    publish_now_roasting(
        path,
        repo_url="https://github.com/heygen-com/hyperframes",
        submitter="heyular",
        repo_slug="heygen-com/hyperframes",
    )
    snap = read_now_roasting(path)
    assert snap is not None
    assert snap.submitter == "heyular"


def test_publish_writes_schema_version(tmp_path) -> None:
    """The reader requires schema_version=1; the writer must always
    produce that field so the file can be parsed back."""
    path = tmp_path / "now_roasting.json"
    publish_now_roasting(path, repo_url="https://github.com/foo/bar")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1


def test_read_returns_none_for_missing_file(tmp_path) -> None:
    """First boot — file doesn't exist yet. The reader returns None
    and the orchestrator falls back to chat_requests-based logic."""
    assert read_now_roasting(tmp_path / "never_existed.json") is None


def test_read_returns_none_when_stale(tmp_path) -> None:
    """File exists but was last modified more than `max_age_sec` ago.
    The show probably stopped — don't keep showing the old repo."""
    path = tmp_path / "now_roasting.json"
    publish_now_roasting(path, repo_url="https://github.com/foo/bar")
    # Backdate the mtime so the file looks ancient.
    ancient = time.time() - 3600.0  # 1 hour ago
    os.utime(path, (ancient, ancient))
    assert read_now_roasting(path, max_age_sec=600.0) is None


def test_read_accepts_file_within_freshness_window(tmp_path) -> None:
    """File is N seconds old, within the window — returns the snapshot."""
    path = tmp_path / "now_roasting.json"
    publish_now_roasting(path, repo_url="https://github.com/foo/bar")
    fresh = time.time() - 60.0  # 1 minute ago
    os.utime(path, (fresh, fresh))
    snap = read_now_roasting(path, max_age_sec=600.0)
    assert snap is not None
    assert snap.repo_url == "https://github.com/foo/bar"


def test_read_returns_none_on_malformed_json(tmp_path) -> None:
    """Hand-edited or corrupted file. Don't crash — None and let the
    overlay fall back."""
    path = tmp_path / "now_roasting.json"
    path.write_text("not valid json {{{", encoding="utf-8")
    assert read_now_roasting(path) is None


def test_read_returns_none_on_wrong_schema_version(tmp_path) -> None:
    """A future revision can bump the version. Until a migration is
    added, unknown versions read as missing (always safe)."""
    path = tmp_path / "now_roasting.json"
    path.write_text(
        json.dumps({
            "schema_version": 999,
            "repo_url": "https://github.com/foo/bar",
        }),
        encoding="utf-8",
    )
    assert read_now_roasting(path) is None


def test_read_returns_none_when_repo_url_missing(tmp_path) -> None:
    """An entry with no repo_url is meaningless — return None."""
    path = tmp_path / "now_roasting.json"
    path.write_text(
        json.dumps({"schema_version": 1, "repo_url": ""}),
        encoding="utf-8",
    )
    assert read_now_roasting(path) is None


def test_publish_overwrites_previous_snapshot(tmp_path) -> None:
    """When the next episode opens, the snapshot must reflect THAT
    episode, not the previous one."""
    path = tmp_path / "now_roasting.json"
    publish_now_roasting(path, repo_url="https://github.com/old/repo")
    publish_now_roasting(path, repo_url="https://github.com/new/repo", submitter="bob")
    snap = read_now_roasting(path)
    assert snap is not None
    assert snap.repo_url == "https://github.com/new/repo"
    assert snap.submitter == "bob"


def test_publish_handles_empty_submitter_as_none(tmp_path) -> None:
    """The reader treats empty-string submitter the same as None
    (overlay shows no '@user's pick' line for seed/trending)."""
    path = tmp_path / "now_roasting.json"
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "repo_url": "https://github.com/foo/bar",
            "submitter": "",
        }),
        encoding="utf-8",
    )
    snap = read_now_roasting(path)
    assert snap is not None
    assert snap.submitter is None


def test_publish_creates_parent_directories(tmp_path) -> None:
    """state/ might not exist yet on a fresh install. Don't fail —
    same behavior as cost_cap.py and anti_repeat_store.py."""
    path = tmp_path / "deep" / "state" / "now_roasting.json"
    assert not path.parent.exists()
    assert publish_now_roasting(path, repo_url="https://github.com/foo/bar") is True
    assert path.exists()
