"""ShowConversation JSONL: write/read round-trip + survives bad lines."""

from __future__ import annotations

from showrunner.show_conversation import (
    TYPE_SCENE_SPOKEN,
    TYPE_SESSION_START,
    ConversationRecord,
    ShowConversation,
)


def test_append_and_read_roundtrip(tmp_path) -> None:
    conv = ShowConversation(tmp_path / "conv.jsonl", session_id="s1")
    conv.append_scene_spoken(
        repo_url="https://github.com/o/r", repo_slug="o/r",
        scene_title="claim", source="episode", narration="First.",
    )
    conv.append_scene_spoken(
        repo_url="https://github.com/o/r", repo_slug="o/r",
        scene_title="verdict", source="episode", narration="Second.",
    )
    conv.append_verdict(repo_url="https://github.com/o/r", repo_slug="o/r", score=82, verdict_line="Ship it.")

    narr = conv.recent_narrations(2)
    assert [r.narration for r in narr] == ["Second.", "First."]  # newest first
    v = conv.last_verdict()
    assert v is not None and v.score == 82
    conv.close()


def test_read_survives_bad_lines(tmp_path) -> None:
    p = tmp_path / "conv.jsonl"
    conv = ShowConversation(p, session_id="s1")
    conv.append_scene_spoken(
        repo_url=None, repo_slug="o/r", scene_title="a", source="episode", narration="good-1",
    )
    # Inject a corrupt line and a blank line between good records.
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("{ this is not json\n")
        fh.write("\n")
        fh.write('{"missing": "uuid and type"}\n')
    conv.append_scene_spoken(
        repo_url=None, repo_slug="o/r", scene_title="b", source="episode", narration="good-2",
    )

    narr = conv.recent_narrations(5)
    assert [r.narration for r in narr] == ["good-2", "good-1"]


def test_session_start_written_on_open(tmp_path) -> None:
    p = tmp_path / "conv.jsonl"
    ShowConversation(p, session_id="s1", session_meta={"show_id": "x"})
    first = next(
        r for r in (ConversationRecord.from_json(line) for line in p.read_text().splitlines())
        if r is not None
    )
    assert first.type == TYPE_SESSION_START
    assert first.session_id == "s1"


def test_writes_after_close_are_dropped(tmp_path) -> None:
    p = tmp_path / "conv.jsonl"
    conv = ShowConversation(p, session_id="s1")
    conv.close()
    conv.append_scene_spoken(
        repo_url=None, repo_slug="o/r", scene_title="late", source="episode", narration="nope",
    )
    assert conv.recent_narrations(5) == []
