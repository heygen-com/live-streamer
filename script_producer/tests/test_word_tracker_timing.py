"""WordTracker marker scheduling timing.

These tests pin the most important sync rule for the demo: marker fires use
the browser/HLS playback anchor, not API status timing. HeyGen word events can
arrive ahead of playback; only the player anchor tells us when OBS viewers
will actually hear a word.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from script_producer import markers
from script_producer.word_tracker import (
    _ActiveSegment,
    _PATH_B_FALLBACK_DELAY_SEC,
    _compute_marker_schedule,
    _marker_lead_ms,
    WordTracker,
)


def test_schedule_uses_player_anchor_even_when_legacy_heygen_anchor_exists():
    """A server-side t0 estimate can be present in old payloads, but it must
    not win. Playback-visible sync comes from the HLS element."""
    scheduled_ms, path = _compute_marker_schedule(
        anchor={
            "session_id": "session-a",
            "wall_time_at_session_t0_ms": 100_000,
            "wall_time_at_heygen_audio_t0_ms": 500_000,
        },
        current_session_id="session-a",
        word_start_sec=12.5,
        now_ms=90_000,
    )

    assert path == "A-player"
    assert scheduled_ms == pytest.approx(112_500)


def test_schedule_falls_back_when_anchor_session_does_not_match():
    now_ms = 90_000
    scheduled_ms, path = _compute_marker_schedule(
        anchor={
            "session_id": "old-session",
            "wall_time_at_session_t0_ms": 100_000,
        },
        current_session_id="new-session",
        word_start_sec=12.5,
        now_ms=now_ms,
    )

    assert path == "B"
    assert scheduled_ms == pytest.approx(now_ms + _PATH_B_FALLBACK_DELAY_SEC * 1000)


def test_schedule_falls_back_when_word_timestamp_is_missing():
    now_ms = 90_000
    scheduled_ms, path = _compute_marker_schedule(
        anchor={
            "session_id": "session-a",
            "wall_time_at_session_t0_ms": 100_000,
        },
        current_session_id="session-a",
        word_start_sec=None,
        now_ms=now_ms,
    )

    assert path == "B"
    assert scheduled_ms == pytest.approx(now_ms + _PATH_B_FALLBACK_DELAY_SEC * 1000)


def test_schedule_falls_back_when_anchor_payload_is_malformed():
    now_ms = 90_000
    scheduled_ms, path = _compute_marker_schedule(
        anchor={"session_id": "session-a"},
        current_session_id="session-a",
        word_start_sec=12.5,
        now_ms=now_ms,
    )

    assert path == "B"
    assert scheduled_ms == pytest.approx(now_ms + _PATH_B_FALLBACK_DELAY_SEC * 1000)


def test_cue_marker_lead_ms_offsets_visual_schedule():
    marker = markers.Marker(
        type="CUE",
        char_offset=12,
        payload='{"op":"point","target":"pricing table","lead_ms":-400}',
    )

    assert _marker_lead_ms(marker) == -400


def test_non_cue_marker_has_no_visual_schedule_offset():
    marker = markers.Marker(type="HIGHLIGHT", char_offset=12, payload="pricing table")

    assert _marker_lead_ms(marker) == 0


def test_invalid_cue_payload_has_no_visual_schedule_offset():
    marker = markers.Marker(type="CUE", char_offset=12, payload="not-json")

    assert _marker_lead_ms(marker) == 0


def test_active_segment_ignores_unrelated_words_until_prefix_is_confirmed():
    tracker = object.__new__(WordTracker)
    fired: list[str] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append(f"{marker.type}:{word_entry['word']}")

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text = "Live browser check starts now. I will highlight the pricing limits column."
    seg = _ActiveSegment(
        segment_id="seg-1",
        stripped_text=text,
        markers=[markers.Marker(type="CUE", char_offset=text.index("pricing"), payload="{}")],
    )

    for word in ("old", "filler", "pricing", "limits"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    assert seg.char_cursor == 0
    assert fired == []

    for word in ("Live", "browser"):
        tracker._advance_cursor(seg, {"word": word, "start": 2.0, "end": 2.1})

    assert seg.prefix_confirmed is False
    assert fired == []

    tracker._advance_cursor(seg, {"word": "check", "start": 2.2, "end": 2.3})
    assert seg.prefix_confirmed is True
    assert fired == []

    for word in ("starts", "now", "I", "will", "highlight", "the", "pricing"):
        tracker._advance_cursor(seg, {"word": word, "start": 2.4, "end": 2.5})

    assert fired == ["CUE:pricing"]


def test_clock_anchor_from_stale_session_does_not_replace_current_anchor():
    tracker = object.__new__(WordTracker)
    active_anchor = {
        "session_id": "active-session",
        "wall_time_at_session_t0_ms": 100_000,
        "sampled_at_wall_ms": 101_000,
        "sample_video_current_time_sec": 1.0,
    }
    tracker._current_session_id = "active-session"  # type: ignore[attr-defined]
    tracker._latest_anchor = active_anchor  # type: ignore[attr-defined]
    tracker._anchors_by_session = {"active-session": active_anchor}  # type: ignore[attr-defined]

    tracker._handle_clock_frame(
        'event: clock_anchor\ndata: {"session_id":"old-session","wall_time_at_session_t0_ms":200000}\n\n'
    )

    assert tracker._latest_anchor is active_anchor  # type: ignore[attr-defined]
    assert tracker._anchors_by_session["old-session"]["wall_time_at_session_t0_ms"] == 200_000  # type: ignore[attr-defined]


def test_clock_anchor_from_current_session_replaces_current_anchor():
    tracker = object.__new__(WordTracker)
    tracker._current_session_id = "active-session"  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._anchors_by_session = {}  # type: ignore[attr-defined]

    tracker._handle_clock_frame(
        'event: clock_anchor\ndata: {"session_id":"active-session","wall_time_at_session_t0_ms":300000}\n\n'
    )

    assert tracker._latest_anchor["wall_time_at_session_t0_ms"] == 300_000  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_marker_waits_for_latest_player_anchor_before_firing():
    """If the wrapper re-anchors after scheduling, CUEs must follow currentTime.

    Old behavior precomputed a wall-clock sleep once. If playback stalled after
    that, the marker still fired at the old wall time even though video.currentTime
    had not reached the word yet.
    """
    tracker = object.__new__(WordTracker)
    now_ms = time.time() * 1000.0
    tracker._latest_anchor = {
        "session_id": "session-a",
        "wall_time_at_session_t0_ms": now_ms - 900.0,
    }  # type: ignore[attr-defined]
    tracker._current_session_id = "session-a"  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._stop = asyncio.Event()  # type: ignore[attr-defined]
    fired: list[str] = []

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append(path)

    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]
    seg = _ActiveSegment(
        segment_id="seg-1",
        stripped_text="Live browser check starts now.",
        markers=[],
    )
    marker = markers.Marker(type="CUE", char_offset=0, payload='{"op":"point","target":"x"}')

    tracker._schedule_marker_fire(seg, marker, {"word": "starts", "start": 1.0, "end": 1.2})
    tracker._latest_anchor = {
        "session_id": "session-a",
        "wall_time_at_session_t0_ms": time.time() * 1000.0 + 10_000.0,
    }  # type: ignore[attr-defined]

    await asyncio.sleep(0.2)
    assert fired == []

    tracker._latest_anchor = {
        "session_id": "session-a",
        "wall_time_at_session_t0_ms": time.time() * 1000.0 - 1_100.0,
    }  # type: ignore[attr-defined]
    await asyncio.sleep(0.1)
    assert fired == ["A-player"]
