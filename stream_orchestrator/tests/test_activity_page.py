"""Activity page contract pins for timed cue events."""

from __future__ import annotations

from pathlib import Path

import pytest


_ACTIVITY_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "activity.html"


@pytest.fixture(scope="module")
def activity_html() -> str:
    assert _ACTIVITY_HTML.is_file(), f"activity.html missing at {_ACTIVITY_HTML}"
    return _ACTIVITY_HTML.read_text(encoding="utf-8")


def test_activity_page_handles_generic_cue_events(activity_html: str) -> None:
    assert "body.marker_type === 'SEG_START'" in activity_html
    assert "handleActionMarker(body)" in activity_html
    assert "ev.marker_type === 'CUE'" in activity_html
    assert "JSON.parse(ev.payload || '{}')" in activity_html


def test_activity_page_maps_legacy_markers_to_actions(activity_html: str) -> None:
    assert "ev.marker_type === 'HIGHLIGHT'" in activity_html
    assert "ev.marker_type === 'VIEW'" in activity_html


def test_activity_page_has_visible_cue_proof_layer(activity_html: str) -> None:
    assert 'id="cue-focus"' in activity_html
    assert 'id="cue-cursor"' in activity_html
    assert "showCueAtTarget" in activity_html
    assert "deterministicBox" in activity_html
