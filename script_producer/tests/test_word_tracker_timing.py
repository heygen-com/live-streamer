"""WordTracker marker scheduling timing.

These tests pin the most important sync rule for the demo: marker fires use
the browser/HLS playback anchor, not API status timing. HeyGen word events can
arrive ahead of playback; only the player anchor tells us when OBS viewers
will actually hear a word.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque

import pytest

from script_producer import word_tracker as word_tracker_module
from script_producer import markers
from script_producer.word_tracker import (
    _ActiveSegment,
    _compute_marker_schedule,
    _is_alignment_control_token,
    _marker_lead_ms,
    WordTracker,
)


def _player_anchor(session_id: str, player_time_sec: float) -> dict:
    now_ms = time.time() * 1000.0
    return {
        "session_id": session_id,
        "wall_time_at_session_t0_ms": now_ms - player_time_sec * 1000.0,
        "sampled_at_wall_ms": now_ms,
        "sample_video_current_time_sec": player_time_sec,
    }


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


def test_schedule_refuses_when_anchor_session_does_not_match():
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

    assert path == "no-player-clock"
    assert scheduled_ms is None


def test_schedule_refuses_when_word_timestamp_is_missing():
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

    assert path == "no-player-clock"
    assert scheduled_ms is None


def test_schedule_refuses_when_anchor_payload_is_malformed():
    now_ms = 90_000
    scheduled_ms, path = _compute_marker_schedule(
        anchor={"session_id": "session-a"},
        current_session_id="session-a",
        word_start_sec=12.5,
        now_ms=now_ms,
    )

    assert path == "no-player-clock"
    assert scheduled_ms is None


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


def test_alignment_control_tokens_do_not_advance_cursor_or_prefix_gate():
    assert _is_alignment_control_token("[sighs]") is True
    assert _is_alignment_control_token("[curious]") is True
    assert _is_alignment_control_token("<start>") is True
    assert _is_alignment_control_token("[beta]") is False

    tracker = object.__new__(WordTracker)
    fired: list[str] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append(f"{marker.type}:{word_entry['word']}")

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text = "Okay now we highlight pricing."
    seg = _ActiveSegment(
        segment_id="seg-voice",
        stripped_text=text,
        markers=[markers.Marker(type="CUE", char_offset=text.index("pricing"), payload="{}")],
    )

    for word in ("[sighs]", "Okay", "<start>", "now", "we", "highlight", "[curious]", "pricing"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    assert seg.prefix_confirmed is True
    assert fired == ["CUE:pricing"]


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


def test_provider_hyphenated_word_can_confirm_split_prefix_tokens():
    tracker = object.__new__(WordTracker)
    fired: list[str] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append(f"{marker.type}:{word_entry['word']}")

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text = "Sixty-four thousand stars is the opening receipt."
    seg = _ActiveSegment(
        segment_id="seg-hyphen",
        stripped_text=text,
        markers=[markers.Marker(type="CUE", char_offset=text.index("stars"), payload="{}")],
    )

    for word in ("Sixty-four", "thousand", "stars"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    assert seg.prefix_confirmed is True
    assert fired == ["CUE:stars"]


def test_marker_fires_with_small_cursor_boundary_tolerance():
    tracker = object.__new__(WordTracker)
    fired: list[str] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append(f"{marker.type}:{word_entry['word']}")

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text = "Live browser check starts now."
    seg = _ActiveSegment(
        segment_id="seg-boundary",
        stripped_text=text,
        markers=[markers.Marker(type="CUE", char_offset=text.index("now") + 5, payload="{}")],
    )

    for word in ("Live", "browser", "check", "starts", "now"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    assert fired == ["CUE:now"]


@pytest.mark.asyncio
async def test_set_active_segment_queues_instead_of_replacing_active():
    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]

    await tracker.set_active_segment("seg-1", "First segment starts now.", "[]")
    await tracker.set_active_segment("seg-2", "Second segment starts now.", "[]")

    assert tracker._active.segment_id == "seg-1"  # type: ignore[attr-defined]
    assert [seg.segment_id for seg in tracker._pending_segments] == ["seg-2"]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_word_batch_advances_through_queued_segments_in_spoken_order():
    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._current_session_id = None  # type: ignore[attr-defined]
    fired: list[tuple[str, str]] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append((seg.segment_id, word_entry["word"]))

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text_1 = "First segment says alpha now."
    text_2 = "Second segment says beta now."
    markers_1 = json.dumps([{"type": "CUE", "char_offset": text_1.index("alpha"), "payload": "{}"}])
    markers_2 = json.dumps([{"type": "CUE", "char_offset": text_2.index("beta"), "payload": "{}"}])

    await tracker.set_active_segment("seg-1", text_1, markers_1)
    await tracker.set_active_segment("seg-2", text_2, markers_2)
    words = [
        {"word": word, "start": float(index), "end": float(index) + 0.1}
        for index, word in enumerate("First segment says alpha now Second segment says beta now".split())
    ]

    await tracker._handle_word_batch(json.dumps({"words": words}))  # type: ignore[attr-defined]

    assert fired == [("seg-1", "alpha"), ("seg-2", "beta")]
    assert tracker._active.segment_id == "seg-2"  # type: ignore[attr-defined]
    assert list(tracker._pending_segments) == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_session_swap_reports_active_and_pending_segments_as_abandoned():
    abandoned: list[tuple[str, str, dict]] = []

    async def on_abandoned(segment_id: str, reason: str, details: dict) -> None:
        abandoned.append((segment_id, reason, details))

    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._current_session_id = "old-session"  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._anchors_by_session = {}  # type: ignore[attr-defined]
    tracker._on_segment_abandoned = on_abandoned  # type: ignore[attr-defined]

    text_1 = "First segment says alpha now."
    text_2 = "Second segment says beta now."
    markers_1 = json.dumps([{"type": "CUE", "char_offset": text_1.index("alpha"), "payload": "{}"}])
    markers_2 = json.dumps([{"type": "CUE", "char_offset": text_2.index("beta"), "payload": "{}"}])

    await tracker.set_active_segment("seg-1", text_1, markers_1)
    await tracker.set_active_segment("seg-2", text_2, markers_2)
    await tracker._handle_swap(  # type: ignore[attr-defined]
        json.dumps({
            "previous_session_id": "old-session",
            "new_session_id": "new-session",
            "reason": "idle_timeout",
        })
    )

    assert [(segment_id, reason) for segment_id, reason, _ in abandoned] == [
        ("seg-1", "session_swap"),
        ("seg-2", "session_swap_pending"),
    ]
    assert abandoned[0][2]["swap_reason"] == "idle_timeout"
    assert abandoned[0][2]["active"] is True
    assert abandoned[1][2]["active"] is False
    assert tracker._active is None  # type: ignore[attr-defined]
    assert list(tracker._pending_segments) == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_prefix_timeout_abandons_promoted_segment():
    abandoned: list[tuple[str, str, dict]] = []

    async def on_abandoned(segment_id: str, reason: str, details: dict) -> None:
        abandoned.append((segment_id, reason, details))

    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._on_segment_abandoned = on_abandoned  # type: ignore[attr-defined]

    await tracker.set_active_segment("seg-timeout", "This segment never starts.", "[]")
    tracker._active.started_at -= word_tracker_module._PREFIX_CONFIRM_TIMEOUT_SEC + 1.0  # type: ignore[attr-defined]

    await tracker._check_tracking_timeouts_once()  # type: ignore[attr-defined]

    assert [(segment_id, reason) for segment_id, reason, _ in abandoned] == [
        ("seg-timeout", "prefix_timeout")
    ]
    assert abandoned[0][2]["active"] is True
    assert tracker._active is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_no_tail_timeout_fire_for_remaining_markers():
    tracker = object.__new__(WordTracker)
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    fired: list[tuple[str, str | None]] = []

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append((marker.type, path))

    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]
    text = "Opening fallback source now."
    marker = markers.Marker(type="CUE", char_offset=text.index("source"), payload='{"op":"navigate","target":"x"}')
    seg = _ActiveSegment(
        segment_id="seg-tail",
        stripped_text=text,
        markers=[marker],
    )
    seg.prefix_confirmed = True
    seg.last_word_at = time.monotonic() - 999.0
    tracker._active = seg  # type: ignore[attr-defined]

    await tracker._check_tracking_timeouts_once()  # type: ignore[attr-defined]

    assert fired == []
    assert seg.next_marker_idx == 0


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
    tracker._latest_anchor = _player_anchor("session-a", 0.9)  # type: ignore[attr-defined]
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
    tracker._latest_anchor = _player_anchor("session-a", 0.0)  # type: ignore[attr-defined]

    await asyncio.sleep(0.2)
    assert fired == []

    tracker._latest_anchor = _player_anchor("session-a", 1.1)  # type: ignore[attr-defined]
    await asyncio.sleep(0.1)
    assert fired == ["A-player"]


@pytest.mark.asyncio
async def test_marker_with_timestamp_waits_for_future_player_anchor():
    """No player anchor at schedule time is not a reason to use wall-clock
    fallback. The marker can still wait until a valid anchor arrives."""
    tracker = object.__new__(WordTracker)
    tracker._latest_anchor = None  # type: ignore[attr-defined]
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
    await asyncio.sleep(0.1)
    assert fired == []

    tracker._latest_anchor = _player_anchor("session-a", 1.1)  # type: ignore[attr-defined]
    await asyncio.sleep(0.1)
    assert fired == ["A-player"]


@pytest.mark.asyncio
async def test_marker_without_word_timestamp_is_not_scheduled():
    tracker = object.__new__(WordTracker)
    tracker._latest_anchor = _player_anchor("session-a", 1.0)  # type: ignore[attr-defined]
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

    tracker._schedule_marker_fire(seg, marker, {"word": "starts"})

    assert fired == []
    assert tracker._pending_marker_tasks == set()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_marker_does_not_fire_when_player_anchor_stalls(monkeypatch):
    """A matching session anchor is not sufficient if video.currentTime is
    frozen. The marker must wait for the media clock instead of using a
    wall-clock fallback.
    """
    monkeypatch.setattr(
        word_tracker_module,
        "_player_time_sec_from_anchor",
        lambda *, anchor, current_session_id, now_ms: 1.0,
    )

    tracker = object.__new__(WordTracker)
    tracker._latest_anchor = _player_anchor("session-a", 1.0)  # type: ignore[attr-defined]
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

    tracker._schedule_marker_fire(seg, marker, {"word": "starts", "start": 10.0, "end": 10.2})

    await asyncio.sleep(0.35)
    assert fired == []


@pytest.mark.asyncio
async def test_marker_does_not_fire_from_stale_player_anchor():
    tracker = object.__new__(WordTracker)
    stale_anchor = _player_anchor("session-a", 10.0)
    stale_anchor["sampled_at_wall_ms"] = time.time() * 1000.0 - 5_000.0
    tracker._latest_anchor = stale_anchor  # type: ignore[attr-defined]
    tracker._current_session_id = "session-a"  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._stop = asyncio.Event()  # type: ignore[attr-defined]
    fired: list[str] = []

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append(path)

    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]
    seg = _ActiveSegment(
        segment_id="seg-stale",
        stripped_text="Open this only on a fresh player clock.",
        markers=[],
    )
    marker = markers.Marker(type="CUE", char_offset=0, payload='{"op":"point","target":"x"}')

    tracker._schedule_marker_fire(seg, marker, {"word": "Open", "start": 1.0, "end": 1.2})

    await asyncio.sleep(0.2)
    assert fired == []

    tracker._latest_anchor = _player_anchor("session-a", 1.1)  # type: ignore[attr-defined]
    await asyncio.sleep(0.1)
    assert fired == ["A-player"]


@pytest.mark.asyncio
async def test_glued_boundary_token_promotes_between_sub_tokens():
    """HeyGen can emit a single word token straddling a segment boundary.

    Live run (2026-05-26) had segments pushed back-to-back where seg 0002
    ended with `... victory lap later.` and seg 0003 started with
    `'Graphs that teach, not graphs that impress.'`. HeyGen's TTS emitted
    a single token `later.'Graphs` for the boundary, then `that`, `teach,`,
    and the rest. Pre-fix, all sub-tokens of `later.'Graphs` were routed
    to whichever segment was active at function-entry time (seg 0002).
    The `Graphs` sub-token was burned against seg 0002's char_cursor; by
    the time seg 0003 was promoted, its prefix gate was waiting for
    `Graphs`, but `Graphs` had already been consumed — so the gate timed
    out 45 s later and seg 0003's markers were dropped silently.

    This test pins the fix: between sub-tokens of one raw word entry,
    re-check whether the current active segment is complete and promote
    BEFORE routing the next sub-token. The new-segment sub-token then
    reaches the new segment's prefix gate and confirms in order.
    """
    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._current_session_id = None  # type: ignore[attr-defined]
    fired: list[tuple[str, str]] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append((seg.segment_id, marker.payload))

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]

    text_1 = (
        "I am going to slow down on this page and keep the camera honest. "
        "I will scroll once for context, then judge what is actually on screen. "
        "Polish note: evidence first, victory lap later."
    )
    text_2 = (
        "'Graphs that teach, not graphs that impress' — "
        "that's the best About blurb I've seen this week."
    )
    markers_1 = json.dumps(
        [{"type": "CUE", "char_offset": text_1.index("evidence first"), "payload": "seg1-cue"}]
    )
    markers_2 = json.dumps(
        [{"type": "CUE", "char_offset": text_2.index("best About"), "payload": "seg2-cue"}]
    )

    await tracker.set_active_segment("seg-1", text_1, markers_1)
    await tracker.set_active_segment("seg-2", text_2, markers_2)

    # Stream a realistic word sequence that ends seg-1 with the boundary-glued
    # token. Pre-fix, `Graphs` is eaten by seg-1's cursor and seg-2's prefix
    # gate never sees it -> seg2-cue would not fire.
    seg1_words = (
        "I am going to slow down on this page and keep the camera honest "
        "I will scroll once for context then judge what is actually on screen "
        "Polish note: evidence first, victory lap"
    ).split()
    seg2_words = ["that", "teach,", "not", "graphs", "that", "impress", "—",
                  "that's", "the", "best", "About", "blurb", "I've", "seen", "this", "week."]
    glued = "later.'Graphs"  # the boundary token from the live trace

    words = [
        {"word": w, "start": float(idx), "end": float(idx) + 0.2}
        for idx, w in enumerate(seg1_words)
    ]
    words.append({"word": glued, "start": float(len(seg1_words)), "end": float(len(seg1_words)) + 0.2})
    for offset, w in enumerate(seg2_words, start=1):
        idx = len(seg1_words) + offset
        words.append({"word": w, "start": float(idx), "end": float(idx) + 0.2})

    await tracker._handle_word_batch(json.dumps({"words": words}))  # type: ignore[attr-defined]

    # Both markers must fire — proves that:
    #   (1) seg-1's CUE on "evidence first" fired against seg-1's cursor,
    #   (2) the glued `later.'Graphs` token promoted between its sub-tokens
    #       and routed `Graphs` to seg-2's prefix gate,
    #   (3) seg-2's prefix confirmed in order and its CUE on "best About"
    #       fired against seg-2's cursor.
    assert ("seg-1", "seg1-cue") in fired, f"seg-1 cue did not fire; fired={fired}"
    assert ("seg-2", "seg2-cue") in fired, f"seg-2 cue did not fire (boundary bug); fired={fired}"

    # Final state: seg-2 should be active with prefix confirmed.
    assert tracker._active.segment_id == "seg-2"  # type: ignore[attr-defined]
    assert tracker._active.prefix_confirmed is True  # type: ignore[attr-defined]
    assert list(tracker._pending_segments) == []  # type: ignore[attr-defined]
