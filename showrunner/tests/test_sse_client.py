from showrunner.sse_client import decode_segment_change, segments_url


def test_segments_url_trims_trailing_slash():
    assert segments_url("http://127.0.0.1:8765/") == "http://127.0.0.1:8765/activity/segments"


def test_decode_segment_change_accepts_marker_event():
    event = decode_segment_change("segment_change", '{"marker_type":"CUE","payload":"{}","segment_id":"seg-1"}')

    assert event == {"marker_type": "CUE", "payload": "{}", "segment_id": "seg-1"}


def test_decode_segment_change_ignores_other_event_names():
    assert decode_segment_change("message", '{"marker_type":"CUE"}') is None


def test_decode_segment_change_rejects_bad_payloads():
    assert decode_segment_change("segment_change", "not json") is None
    assert decode_segment_change("segment_change", "[]") is None
