"""Tests for the cross-session anti-repeat persistence layer.

Mirrors the patterns from test_cost_cap.py (atomic JSON, fail-safe load).
"""

from __future__ import annotations

import json

import pytest

from showrunner.anti_repeat_store import (
    AntiRepeatState,
    load_state,
    save_state,
)


def test_load_returns_empty_state_when_file_missing(tmp_path) -> None:
    """Boot path: first ever run, no prior state file. Loader must
    NOT raise — just return empty state. Same fallback as no-persistence
    behaviour."""
    state = load_state(tmp_path / "anti_repeat.json")
    assert state == AntiRepeatState()
    assert state.recently_visited == ()
    assert state.recent_spoken_texts == ()


def test_save_then_load_round_trips(tmp_path) -> None:
    path = tmp_path / "anti_repeat.json"
    original = AntiRepeatState(
        recently_visited=(
            "https://github.com/astral-sh/ruff",
            "https://github.com/twentyhq/twenty",
        ),
        recent_spoken_texts=(
            "The pitch says agentic framework, sure.",
            "Install is pip install bar, fine.",
        ),
    )
    assert save_state(path, original) is True
    loaded = load_state(path)
    assert loaded == original


def test_save_writes_schema_version_and_lists(tmp_path) -> None:
    """The persisted JSON must include the schema_version field so a
    future revision can migrate or fall back cleanly. Lists, not
    tuples, since JSON has no tuple type."""
    path = tmp_path / "anti_repeat.json"
    save_state(path, AntiRepeatState(recently_visited=("a", "b")))
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["recently_visited"] == ["a", "b"]
    assert payload["recent_spoken_texts"] == []


def test_load_returns_empty_on_malformed_json(tmp_path) -> None:
    """File exists but is garbage. Loader logs a warning and returns
    empty state — the show must boot."""
    path = tmp_path / "anti_repeat.json"
    path.write_text("not valid json{{{", encoding="utf-8")
    state = load_state(path)
    assert state == AntiRepeatState()


def test_load_returns_empty_on_wrong_shape(tmp_path) -> None:
    """File parses as JSON but isn't a dict. Loader bails gracefully."""
    path = tmp_path / "anti_repeat.json"
    path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    state = load_state(path)
    assert state == AntiRepeatState()


def test_load_returns_empty_on_schema_version_mismatch(tmp_path) -> None:
    """A future revision can bump schema_version. Until a migration is
    added, unknown versions fall back to empty state (always safe)."""
    path = tmp_path / "anti_repeat.json"
    path.write_text(
        json.dumps({"schema_version": 999, "recently_visited": ["a"]}),
        encoding="utf-8",
    )
    state = load_state(path)
    assert state == AntiRepeatState()


def test_load_returns_empty_when_field_types_wrong(tmp_path) -> None:
    """Defensive: a hand-edited file with non-list fields. Don't crash,
    don't load."""
    path = tmp_path / "anti_repeat.json"
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "recently_visited": "not a list",
            "recent_spoken_texts": [],
        }),
        encoding="utf-8",
    )
    state = load_state(path)
    assert state == AntiRepeatState()


def test_load_coerces_non_string_entries(tmp_path) -> None:
    """If a list entry isn't a string (hand-edit or future schema
    drift), drop just that entry — don't lose the whole snapshot."""
    path = tmp_path / "anti_repeat.json"
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "recently_visited": ["url1", 42, None, "url2"],
            "recent_spoken_texts": ["text1", {"not": "a string"}, "text2"],
        }),
        encoding="utf-8",
    )
    state = load_state(path)
    assert state.recently_visited == ("url1", "url2")
    assert state.recent_spoken_texts == ("text1", "text2")


def test_save_is_atomic_via_temp_file(tmp_path, monkeypatch) -> None:
    """Force the json.dump call to fail mid-write — the final file must
    NOT exist (no half-written content). Verifies the temp+rename
    pattern actually atomic-ifies the write."""
    path = tmp_path / "anti_repeat.json"
    # Write a known-good initial state.
    save_state(path, AntiRepeatState(recently_visited=("initial",)))
    initial = path.read_text(encoding="utf-8")

    # Sabotage json.dump to crash mid-write.
    import json as _json
    real_dump = _json.dump

    def _exploding_dump(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(_json, "dump", _exploding_dump)
    result = save_state(path, AntiRepeatState(recently_visited=("doomed",)))
    assert result is False
    monkeypatch.setattr(_json, "dump", real_dump)

    # The previous good state must still be on disk — atomicity holds.
    assert path.read_text(encoding="utf-8") == initial


def test_save_overwrites_existing_state(tmp_path) -> None:
    path = tmp_path / "anti_repeat.json"
    save_state(path, AntiRepeatState(recently_visited=("old",)))
    save_state(path, AntiRepeatState(recently_visited=("new1", "new2")))
    loaded = load_state(path)
    assert loaded.recently_visited == ("new1", "new2")
    assert loaded.recent_spoken_texts == ()


def test_save_creates_parent_directories(tmp_path) -> None:
    """First-ever boot: state/ may not exist yet. The save call should
    create it rather than fail — matches cost_cap.py's behavior."""
    path = tmp_path / "deep" / "nested" / "dir" / "anti_repeat.json"
    assert not path.parent.exists()
    assert save_state(path, AntiRepeatState(recently_visited=("a",))) is True
    assert path.exists()
    loaded = load_state(path)
    assert loaded.recently_visited == ("a",)
