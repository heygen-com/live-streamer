import pytest

from showrunner.cue_events import cue_event_from_marker
from showrunner.cues import CuePayloadError


def test_cue_event_from_cue_marker():
    cue_event = cue_event_from_marker(
        {
            "marker_type": "CUE",
            "payload": '{"op":"click","target":"Pricing nav","lead_ms":-300}',
            "segment_id": "seg-1",
        }
    )

    assert cue_event is not None
    assert cue_event.cue.op == "click"
    assert cue_event.cue.target == "Pricing nav"
    assert cue_event.cue.lead_ms == -300
    assert cue_event.segment_id == "seg-1"


def test_cue_event_from_highlight_marker():
    cue_event = cue_event_from_marker(
        {
            "marker_type": "HIGHLIGHT",
            "payload": "Pricing limits column",
            "segment_id": "seg-1",
        }
    )

    assert cue_event is not None
    assert cue_event.cue.op == "highlight"
    assert cue_event.cue.target == "Pricing limits column"


def test_cue_event_from_view_marker_points_at_payload():
    cue_event = cue_event_from_marker(
        {
            "marker_type": "VIEW",
            "payload": "Search box",
            "segment_id": "seg-1",
        }
    )

    assert cue_event is not None
    assert cue_event.cue.op == "point"
    assert cue_event.cue.target == "Search box"


def test_cue_event_ignores_segment_markers():
    assert cue_event_from_marker({"marker_type": "SEG_START", "payload": "x"}) is None
    assert cue_event_from_marker({"marker_type": "SEG_END", "payload": None}) is None


def test_cue_event_rejects_bad_cue_payload():
    with pytest.raises(CuePayloadError):
        cue_event_from_marker({"marker_type": "CUE", "payload": "not-json"})

