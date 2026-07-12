"""Browser cue payload validation.

The marker itself supplies timing. The JSON payload describes only the
visual/browser action that should fire at that timed point.
"""

from __future__ import annotations

import pytest

from script_producer import cues


def test_parse_valid_highlight_cue():
    cue = cues.parse_payload(
        '{"op":"highlight","target":"pricing limits column","lead_ms":-300}'
    )

    assert cue.op == "highlight"
    assert cue.target == "pricing limits column"
    assert cue.value is None
    assert cue.lead_ms == -300


def test_parse_valid_type_cue_with_value():
    cue = cues.parse_payload('{"op":"type","target":"search box","value":"heygen api"}')

    assert cue.op == "type"
    assert cue.target == "search box"
    assert cue.value == "heygen api"
    assert cue.lead_ms == 0


def test_rejects_non_json_payload():
    with pytest.raises(cues.CuePayloadError, match="valid JSON"):
        cues.parse_payload("highlight pricing")


def test_rejects_unknown_op():
    with pytest.raises(cues.CuePayloadError, match="unsupported cue op"):
        cues.parse_payload('{"op":"purchase","target":"checkout button"}')


def test_rejects_non_integer_lead_ms():
    with pytest.raises(cues.CuePayloadError, match="lead_ms"):
        cues.parse_payload('{"op":"click","target":"Pricing","lead_ms":250.5}')


def test_rejects_out_of_range_lead_ms():
    with pytest.raises(cues.CuePayloadError, match="between -5000 and 5000"):
        cues.parse_payload('{"op":"click","target":"Pricing","lead_ms":-9000}')
