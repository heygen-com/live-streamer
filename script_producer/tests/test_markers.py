"""Marker parsing / stripping / char-offset arithmetic.

This is the unit test the brief explicitly called out as a TDD candidate
(MODULE_2_BRIEF.md §6, MODULE_2_ARCHITECTURE.md §7). Markers parsed wrong
mean Module 3's view changes fire at the wrong moment; [SEG_END] parsed
wrong means covered_repos insertion gates on the wrong word.

Marker syntax (per brief §6):
  [SEG_START: repo_name]
  [SEG_END]
  [VIEW: view_type]
  [HIGHLIGHT: "phrase"]
  [CUE: {"op":"click","target":"Pricing nav"}]

Round-trip invariant:
  raw_script ─── parse ───► (stripped_text, markers)
  markers ──── each.char_offset is a position in stripped_text ────►
    stripped_text[char_offset:char_offset+lookahead] is where the next
    spoken character lives after the marker fires.
"""

from __future__ import annotations

import pytest

from script_producer import markers


# ─── parse: each marker type round-trips correctly ─────────────────────────


def test_parse_seg_start_extracts_repo_name_and_strips():
    raw = "[SEG_START: tj/commander.js] Hello world."
    stripped, m = markers.parse(raw)
    assert stripped == "Hello world."
    assert len(m) == 1
    assert m[0].type == "SEG_START"
    assert m[0].payload == "tj/commander.js"
    assert m[0].char_offset == 0


def test_parse_seg_end_no_payload():
    raw = "Hello world. [SEG_END]"
    stripped, m = markers.parse(raw)
    assert stripped == "Hello world. "
    assert len(m) == 1
    assert m[0].type == "SEG_END"
    assert m[0].payload is None
    # SEG_END is at the position AFTER the trailing space of "Hello world. ",
    # which equals the length of the stripped text.
    assert m[0].char_offset == len(stripped)


def test_parse_view_marker_records_view_type():
    raw = "First sentence. [VIEW: file_tree] Second sentence."
    stripped, m = markers.parse(raw)
    assert stripped == "First sentence.  Second sentence."
    assert len(m) == 1
    assert m[0].type == "VIEW"
    assert m[0].payload == "file_tree"


def test_parse_view_marker_with_file_path_payload():
    raw = "Let me look at [VIEW: file:src/index.ts] the entry point."
    stripped, m = markers.parse(raw)
    assert stripped == "Let me look at  the entry point."
    assert m[0].payload == "file:src/index.ts"


def test_parse_highlight_marker_extracts_quoted_phrase():
    raw = "I want to [HIGHLIGHT: \"emphasize this phrase\"] right here."
    stripped, m = markers.parse(raw)
    assert stripped == "I want to  right here."
    assert m[0].type == "HIGHLIGHT"
    assert m[0].payload == "emphasize this phrase"


def test_parse_cue_marker_extracts_json_payload():
    raw = 'I am opening it now. [CUE: {"op":"click","target":"Pricing nav","lead_ms":-250}] Watch the limits.'
    stripped, m = markers.parse(raw)
    assert stripped == "I am opening it now.  Watch the limits."
    assert m[0].type == "CUE"
    assert m[0].payload == '{"op":"click","target":"Pricing nav","lead_ms":-250}'


# ─── parse: multiple markers in order, with correct cumulative offsets ─────


def test_parse_multiple_markers_records_them_in_order():
    raw = (
        "[SEG_START: foo/bar] Open. "
        "[VIEW: readme] Middle here. "
        '[CUE: {"op":"highlight","target":"install command"}] '
        "[HIGHLIGHT: \"closing line\"] End. "
        "[SEG_END]"
    )
    stripped, m = markers.parse(raw)
    types = [x.type for x in m]
    assert types == ["SEG_START", "VIEW", "CUE", "HIGHLIGHT", "SEG_END"]
    # Order preserved by char_offset.
    offsets = [x.char_offset for x in m]
    assert offsets == sorted(offsets)


def test_parse_char_offset_points_into_stripped_text():
    # Stripped text should be exactly the prose-with-markers-removed,
    # and each marker's char_offset points to where the marker *used to be*
    # in the stripped text (i.e., the position of the first character that
    # comes after it).
    raw = "Hello [VIEW: readme] world."
    stripped, m = markers.parse(raw)
    # Stripped = "Hello " + "" + " world." (two spaces around the original marker)
    # The marker was at position 6 (after "Hello ") in the original.
    # In the stripped text, position 6 is the space before "world".
    assert stripped[m[0].char_offset:].startswith(" world.")


def test_parse_no_markers_returns_text_unchanged():
    raw = "Just a sentence. With no markers."
    stripped, m = markers.parse(raw)
    assert stripped == raw
    assert m == []


def test_parse_empty_string():
    stripped, m = markers.parse("")
    assert stripped == ""
    assert m == []


# ─── parse: edge cases ─────────────────────────────────────────────────────


def test_parse_marker_at_very_start():
    raw = "[SEG_START: foo] Opening line."
    stripped, m = markers.parse(raw)
    assert stripped == "Opening line."
    assert m[0].char_offset == 0


def test_parse_marker_at_very_end():
    raw = "Closing line.[SEG_END]"
    stripped, m = markers.parse(raw)
    assert stripped == "Closing line."
    assert m[0].char_offset == len(stripped)


def test_parse_consecutive_markers_no_spacing():
    raw = "Beat one.[VIEW: issues][HIGHLIGHT: \"twenty open\"]Beat two."
    stripped, m = markers.parse(raw)
    assert stripped == "Beat one.Beat two."
    assert len(m) == 2
    assert m[0].type == "VIEW"
    assert m[1].type == "HIGHLIGHT"
    # Both markers fired at the boundary between "Beat one." and "Beat two."
    assert m[0].char_offset == m[1].char_offset == len("Beat one.")


def test_parse_unknown_marker_is_left_intact():
    # We're conservative: only recognized marker types are stripped. Any
    # bracketed text we don't recognize stays in the script. (Avoids
    # eating brackets in normal prose.)
    raw = "Output looks like [TODO: handle later] this."
    stripped, m = markers.parse(raw)
    assert "[TODO: handle later]" in stripped
    assert m == []


def test_parse_seg_start_handles_repo_name_with_special_chars():
    raw = "[SEG_START: @scope/package-name] Opening."
    stripped, m = markers.parse(raw)
    assert stripped == "Opening."
    assert m[0].payload == "@scope/package-name"


# ─── to_json / from_json round-trip ────────────────────────────────────────


def test_markers_to_json_round_trip():
    raw = (
        "[SEG_START: foo/bar] Open. "
        "[VIEW: readme] Mid. "
        "[SEG_END]"
    )
    _, ms = markers.parse(raw)
    encoded = markers.to_json(ms)
    decoded = markers.from_json(encoded)
    assert len(decoded) == len(ms)
    for a, b in zip(ms, decoded):
        assert a.type == b.type
        assert a.char_offset == b.char_offset
        assert a.payload == b.payload


def test_markers_to_json_is_list_of_dicts():
    raw = "[SEG_START: foo] x. [SEG_END]"
    _, ms = markers.parse(raw)
    encoded = markers.to_json(ms)
    # Should be JSON-loadable as a list of {type, char_offset, payload?}.
    import json
    data = json.loads(encoded)
    assert isinstance(data, list)
    for entry in data:
        assert "type" in entry
        assert "char_offset" in entry
