"""Timing debug page contract pins."""

from __future__ import annotations

from pathlib import Path

import pytest


_DEBUG_HTML = Path(__file__).parent.parent / "stream_orchestrator" / "debug.html"


@pytest.fixture(scope="module")
def debug_html() -> str:
    assert _DEBUG_HTML.is_file(), f"debug.html missing at {_DEBUG_HTML}"
    return _DEBUG_HTML.read_text(encoding="utf-8")


def test_debug_page_subscribes_to_session_and_words_streams(debug_html: str) -> None:
    assert "EventSource('/control/sessions')" in debug_html
    assert "EventSource('/producer/words')" in debug_html
    assert "session_change" in debug_html
    assert "swap" in debug_html


def test_debug_page_uses_video_current_time_for_word_status(debug_html: str) -> None:
    assert "const ct = $video.currentTime" in debug_html
    assert "if (ct < r.start) status = 'pending'" in debug_html
    assert "else if (ct <= r.end) status = 'active'" in debug_html
    assert "else status = 'spoken'" in debug_html


def test_debug_page_exposes_stall_and_drift_counters(debug_html: str) -> None:
    assert "wall_elapsed" in debug_html
    assert "drift (wall" in debug_html
    assert "waiting" in debug_html
    assert "playing" in debug_html
    assert "totalStallSec" in debug_html


def test_debug_page_fetches_operator_state(debug_html: str) -> None:
    assert "fetch('/debug/state'" in debug_html
    assert "lastPushTextVal" in debug_html
    assert "debugRunwayVal" in debug_html
    assert "debugRunwaySourceVal" in debug_html
    assert "debugPlayerClockVal" in debug_html
    assert "debugMarkersVal" in debug_html


def test_debug_page_does_not_surface_legacy_producer_silence_indicator(debug_html: str) -> None:
    assert "debugSilenceVal" not in debug_html
    assert "debugIdleRiskVal" not in debug_html
    assert "producer_silence_sec" not in debug_html
    assert "producer_silence_state" not in debug_html


def test_debug_page_shows_expected_cues_on_word_rows(debug_html: str) -> None:
    assert "expectedCue" in debug_html
    assert "word-cue" in debug_html
    assert "buildExpectedCueQueue" in debug_html
    assert "CUE" in debug_html


def test_debug_page_filters_nonverbal_bracket_tokens(debug_html: str) -> None:
    assert "NONVERBAL_TOKEN_RE" in debug_html


def test_debug_page_exposes_claude_and_browser_debug_state(debug_html: str) -> None:
    assert "claudeRequestVal" in debug_html
    assert "claudeResponseVal" in debug_html
    assert "browserOutcomeVal" in debug_html
    assert "browserActionCountVal" in debug_html
    assert "browserErrorCountVal" in debug_html
    assert "showrunner_events" in debug_html
    assert "llm_request" in debug_html
    assert "llm_response" in debug_html
