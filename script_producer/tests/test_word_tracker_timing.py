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


def test_punctuation_only_word_does_not_reset_prefix_gate():
    """Regression for live failure 2026-05-28: seg 0002's stripped text was
    "Installation section — and here's where most repos fumble..." When the
    avatar spoke it, HeyGen emitted the em dash as a STANDALONE word event:
        Installation → section → "—" → and → here's → ...
    The prefix gate matched "Installation" (idx=1) and "section" (idx=2),
    then compared "—" against expected "and" — no match — then checked it
    against first ("Installation") — no match — then FULL-RESET (cursor=0,
    idx=0). The gate could never re-confirm because "Installation" never
    repeated. 45s later prefix_timeout dropped all of seg 0002's markers.
    Same pattern repeated for every downstream segment, killing 13 of 14
    cues in the run.

    Fix: skip word events that contain no alphanumeric content. They
    don't appear in start_tokens (which comes from `[A-Za-z0-9']+`
    matches) and shouldn't participate in gate matching."""
    tracker = object.__new__(WordTracker)
    fired: list[str] = []

    def schedule(seg, marker, word_entry):  # type: ignore[no-untyped-def]
        fired.append(f"{marker.type}:{word_entry['word']}")

    tracker._schedule_marker_fire = schedule  # type: ignore[attr-defined]
    text = "Installation section — and here's where most repos fumble."
    seg = _ActiveSegment(
        segment_id="seg-emdash",
        stripped_text=text,
        markers=[markers.Marker(type="CUE", char_offset=text.index("repos"), payload="{}")],
    )

    # Mirror the live word stream: em dash between section and and.
    for word in ("Installation", "section", "—", "and"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    # Prefix should be confirmed after Installation/section/and; the em
    # dash should have been skipped entirely (not reset the gate).
    assert seg.prefix_confirmed is True, (
        f"prefix not confirmed; start_token_idx={seg.start_token_idx}"
    )
    # The marker (at "repos") fires once the cursor crosses it.
    for word in ("here's", "where", "most", "repos"):
        tracker._advance_cursor(seg, {"word": word, "start": 2.0, "end": 2.1})
    assert fired == ["CUE:repos"]


def test_ellipsis_word_does_not_reset_prefix_gate():
    """Companion to the em-dash case. Any pure-punctuation word event
    must be skipped without affecting the prefix gate."""
    tracker = object.__new__(WordTracker)
    tracker._schedule_marker_fire = lambda *a, **kw: None  # type: ignore[attr-defined]
    text = "Alpha beta gamma delta epsilon."
    seg = _ActiveSegment(segment_id="seg-ellipsis", stripped_text=text, markers=[])

    for word in ("Alpha", "...", "beta", "gamma"):
        tracker._advance_cursor(seg, {"word": word, "start": 1.0, "end": 1.1})

    assert seg.prefix_confirmed is True


def test_peek_promote_when_next_segment_first_word_arrives_at_active_boundary():
    """Regression for the next-segment-word-eaten-by-active class of bug.

    Scenario: active segment's cursor has reached the end of its tokens,
    but `_segment_tracking_complete` is False because not all markers
    have been indexed yet (e.g., the marker at char_offset=N still has
    pending fire-time). The next pending segment's first word arrives.
    Without peek-promote, the active seg's approx-advance would consume
    that word; the next seg's prefix gate would then wait forever for a
    word that already passed.

    Peek-promote check: when active.prefix_confirmed AND
    cursor>=end_cursor AND word not in active's remaining lookahead AND
    next pending's start_tokens[0] matches → promote first, then
    advance the new active."""
    import asyncio
    from collections import deque

    async def run() -> None:
        tracker = object.__new__(WordTracker)
        tracker._active = None  # type: ignore[attr-defined]
        tracker._pending_segments = deque()  # type: ignore[attr-defined]
        tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
        tracker._schedule_marker_fire = lambda *a, **kw: None  # type: ignore[attr-defined]
        tracker._latest_anchor = None  # type: ignore[attr-defined]
        tracker._current_session_id = None  # type: ignore[attr-defined]

        # seg-1: short text, NO markers (so once cursor reaches end the
        # complete-check passes immediately on the next word).
        seg1 = _ActiveSegment(segment_id="seg-1", stripped_text="Alpha beta gamma.", markers=[])
        # Hand-prime prefix as if already confirmed.
        seg1.prefix_confirmed = True
        seg1.char_cursor = len("Alpha beta gamma")  # at end-of-last-token
        tracker._active = seg1  # type: ignore[attr-defined]

        seg2 = _ActiveSegment(segment_id="seg-2", stripped_text="Installation section here.", markers=[])
        tracker._pending_segments.append(seg2)  # type: ignore[attr-defined]

        # The next-segment's first word arrives. Without peek-promote,
        # seg1's approx-advance would consume it.
        tracker._advance_active_or_pending({"word": "Installation", "start": 5.0, "end": 5.1})

        # The active should now be seg-2 with idx=1 (matched start_tokens[0]).
        assert tracker._active is seg2  # type: ignore[attr-defined]
        assert seg2.start_token_idx == 1, (
            f"expected idx=1 after Installation matched start_tokens[0], got {seg2.start_token_idx}"
        )

    asyncio.run(run())


def test_peek_promote_does_not_fire_when_word_still_in_active_lookahead():
    """Defensive: if the incoming word ALSO matches a position later in
    the active segment's text, prefer the active interpretation. The
    peek-promote check should only trigger when the active can no
    longer plausibly consume the word."""
    import asyncio
    from collections import deque

    async def run() -> None:
        tracker = object.__new__(WordTracker)
        tracker._active = None  # type: ignore[attr-defined]
        tracker._pending_segments = deque()  # type: ignore[attr-defined]
        tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
        tracker._schedule_marker_fire = lambda *a, **kw: None  # type: ignore[attr-defined]

        # seg-1 STILL has "Installation" coming up — cursor mid-text.
        seg1 = _ActiveSegment(
            segment_id="seg-1",
            stripped_text="Welcome to the Installation guide for our product.",
            markers=[],
        )
        seg1.prefix_confirmed = True
        seg1.char_cursor = 0  # mid-text, "Installation" is ahead
        tracker._active = seg1  # type: ignore[attr-defined]

        seg2 = _ActiveSegment(segment_id="seg-2", stripped_text="Installation section here.", markers=[])
        tracker._pending_segments.append(seg2)  # type: ignore[attr-defined]

        tracker._advance_active_or_pending({"word": "Installation", "start": 5.0, "end": 5.1})

        # Active should STILL be seg-1; the word was consumed there.
        assert tracker._active is seg1  # type: ignore[attr-defined]
        assert seg2.start_token_idx == 0, "seg2's gate must not have advanced"

    asyncio.run(run())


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
async def test_unconfirmed_but_speaking_segment_fires_cues_blind_not_dropped():
    """When the avatar is demonstrably speaking the active segment (words have
    arrived) but the prefix gate hasn't confirmed, fire its cues best-effort
    instead of dropping ALL of them at prefix_timeout. Verified 2026-06-04
    soak: a frozen browser while the avatar kept talking. Contrast with
    test_prefix_timeout_abandons_promoted_segment (no words → still abandon)."""
    abandoned: list[tuple[str, str, dict]] = []

    async def on_abandoned(segment_id: str, reason: str, details: dict) -> None:
        abandoned.append((segment_id, reason, details))

    fired: list[tuple[str, str | None]] = []

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append((marker.type, path))

    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._on_segment_abandoned = on_abandoned  # type: ignore[attr-defined]
    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]

    text = "Installation section and here is where most repos fumble."
    ms = json.dumps([
        {"type": "CUE", "char_offset": 0, "payload": '{"op":"navigate","target":"x"}'},
        {"type": "HIGHLIGHT", "char_offset": text.index("fumble"), "payload": "{}"},
    ])
    await tracker.set_active_segment("seg-misaligned", text, ms)
    # The avatar IS speaking it (words arrived) but the prefix never confirmed.
    tracker._active.saw_words = True  # type: ignore[attr-defined]
    tracker._active.started_at -= word_tracker_module._SEGMENT_CUE_FALLBACK_SEC + 1.0  # type: ignore[attr-defined]

    await tracker._check_tracking_timeouts_once()  # type: ignore[attr-defined]

    # Both cues fired (blind), segment NOT abandoned, marked tracked.
    assert fired == [("CUE", "fallback-blind"), ("HIGHLIGHT", "fallback-blind")]
    assert abandoned == []
    assert tracker._active is not None  # type: ignore[attr-defined]
    assert tracker._active.prefix_confirmed is True  # type: ignore[attr-defined]
    assert tracker._active.next_marker_idx == 2  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_unconfirmed_without_words_still_abandons_not_fires():
    """Mirror image: prefix unconfirmed AND no words ever arrived (session
    died / segment never spoken) must still abandon, never blind-fire — even
    once past the fallback window but before the 45s abandon threshold."""
    abandoned: list[tuple[str, str, dict]] = []
    fired: list[str] = []

    async def on_abandoned(segment_id: str, reason: str, details: dict) -> None:
        abandoned.append((segment_id, reason, details))

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append(marker.type)

    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._on_segment_abandoned = on_abandoned  # type: ignore[attr-defined]
    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]

    ms = json.dumps([{"type": "CUE", "char_offset": 0, "payload": "{}"}])
    await tracker.set_active_segment("seg-silent", "This segment never starts.", ms)
    # saw_words stays False. Past the fallback window but not the abandon one:
    # nothing should happen yet (no blind fire, no premature abandon).
    tracker._active.started_at -= word_tracker_module._SEGMENT_CUE_FALLBACK_SEC + 1.0  # type: ignore[attr-defined]
    await tracker._check_tracking_timeouts_once()  # type: ignore[attr-defined]
    assert fired == []
    assert abandoned == []
    assert tracker._active is not None  # type: ignore[attr-defined]

    # Past the abandon threshold → abandon (still no blind fire).
    tracker._active.started_at -= word_tracker_module._PREFIX_CONFIRM_TIMEOUT_SEC  # type: ignore[attr-defined]
    await tracker._check_tracking_timeouts_once()  # type: ignore[attr-defined]
    assert fired == []
    assert [reason for _, reason, _ in abandoned] == ["prefix_timeout"]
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
async def test_swap_to_same_session_is_noop_and_keeps_active_segment():
    """M1 now emits an on-connect swap for the CURRENT session too (so a client
    reconnecting after an M1 restart re-syncs). A swap whose new_session_id
    equals the session we're already tracking is a same-session reconnect, NOT a
    real swap — it must NOT cancel cues or abandon the active/pending segments,
    only refresh the anchor."""
    abandoned: list[tuple[str, str, dict]] = []

    async def on_abandoned(segment_id: str, reason: str, details: dict) -> None:
        abandoned.append((segment_id, reason, details))

    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._current_session_id = "sess-1"  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._anchors_by_session = {  # type: ignore[attr-defined]
        "sess-1": {"session_id": "sess-1", "wall_time_at_session_t0_ms": 5000},
    }
    tracker._on_segment_abandoned = on_abandoned  # type: ignore[attr-defined]

    await tracker.set_active_segment(
        "seg-1", "First segment says alpha now.",
        json.dumps([{"type": "CUE", "char_offset": 0, "payload": "{}"}]),
    )
    await tracker._handle_swap(  # type: ignore[attr-defined]
        json.dumps({"previous_session_id": None, "new_session_id": "sess-1", "reason": "connect"})
    )

    assert abandoned == []  # same-session reconnect abandons nothing
    assert tracker._active is not None  # type: ignore[attr-defined]
    assert tracker._active.segment_id == "seg-1"  # type: ignore[attr-defined]
    assert tracker._latest_anchor["wall_time_at_session_t0_ms"] == 5000  # anchor refreshed  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_swap_after_m1_restart_resyncs_session_so_cues_fire_again():
    """Regression for the 2026-06-04 M1-restart browser freeze. After an M1
    PROCESS restart the word_tracker reconnects still pinned to the DEAD old
    session; a clock anchor for the NEW session is rejected as stale, so no cue
    can ever fire (no valid anchor) — the browser freezes while speech keeps
    flowing. M1's on-connect swap must re-point `_current_session_id` to the new
    session so its anchor is then accepted and cues recover."""
    tracker = object.__new__(WordTracker)
    tracker._active = None  # type: ignore[attr-defined]
    tracker._pending_segments = deque()  # type: ignore[attr-defined]
    tracker._active_lock = asyncio.Lock()  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._current_session_id = "dead-old"  # type: ignore[attr-defined]
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._anchors_by_session = {}  # type: ignore[attr-defined]
    tracker._on_segment_abandoned = None  # type: ignore[attr-defined]

    # The freeze state: the new session's anchor arrives but is rejected,
    # because we're still pinned to the dead old session → no valid anchor.
    tracker._handle_clock_frame(  # type: ignore[attr-defined]
        'event: clock_anchor\ndata: {"session_id":"new-sess","wall_time_at_session_t0_ms":700000}\n\n'
    )
    assert tracker._latest_anchor is None  # rejected — cues cannot fire  # type: ignore[attr-defined]

    # M1's on-connect swap re-points us to the new session (the fix).
    await tracker._handle_swap(  # type: ignore[attr-defined]
        json.dumps({"previous_session_id": "dead-old", "new_session_id": "new-sess", "reason": "connect"})
    )
    assert tracker._current_session_id == "new-sess"  # type: ignore[attr-defined]

    # The new session's anchor is now accepted → cue firing recovers.
    tracker._handle_clock_frame(  # type: ignore[attr-defined]
        'event: clock_anchor\ndata: {"session_id":"new-sess","wall_time_at_session_t0_ms":700500}\n\n'
    )
    assert tracker._latest_anchor is not None  # type: ignore[attr-defined]
    assert tracker._latest_anchor["wall_time_at_session_t0_ms"] == 700_500  # type: ignore[attr-defined]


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
