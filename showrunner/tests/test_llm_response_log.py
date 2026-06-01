"""Durable raw-LLM JSONL log: append, read, and survive bad lines."""

from __future__ import annotations

from showrunner.llm_response_log import LLMResponseLog


def test_append_then_read_roundtrip(tmp_path) -> None:
    log = LLMResponseLog(tmp_path / "llm.jsonl")
    assert log.append(kind="scene", raw='{"a": 1}') is True
    assert log.append(kind="episode_author", raw="hello", meta={"repo": "o/r"}) is True

    records = list(LLMResponseLog.read_all(tmp_path / "llm.jsonl"))
    assert [r["kind"] for r in records] == ["scene", "episode_author"]
    assert records[0]["raw"] == '{"a": 1}'
    assert records[1]["meta"] == {"repo": "o/r"}
    assert records[1]["response_chars"] == 5
    assert "ts" in records[0]


def test_read_all_skips_bad_lines(tmp_path) -> None:
    p = tmp_path / "llm.jsonl"
    log = LLMResponseLog(p)
    log.append(kind="scene", raw="good-1")
    # Simulate a crash mid-write / corruption between good records.
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")
        fh.write("\n")  # blank line
    log.append(kind="scene", raw="good-2")

    records = list(LLMResponseLog.read_all(p))
    assert [r["raw"] for r in records] == ["good-1", "good-2"]


def test_read_all_missing_file_is_empty(tmp_path) -> None:
    assert list(LLMResponseLog.read_all(tmp_path / "nope.jsonl")) == []
