import pytest

from showrunner import cues


def test_parse_valid_cue_payload():
    cue = cues.parse_payload('{"op":"click","target":"Pricing nav","lead_ms":-300}')

    assert cue.op == "click"
    assert cue.target == "Pricing nav"
    assert cue.lead_ms == -300


def test_rejects_unknown_op():
    with pytest.raises(cues.CuePayloadError, match="unsupported cue op"):
        cues.parse_payload('{"op":"buy","target":"checkout"}')
