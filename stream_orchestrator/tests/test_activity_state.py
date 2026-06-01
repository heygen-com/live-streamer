"""ActivityState + /activity/segments SSE tests.

ActivityState is the marker-event buffer Module 1 uses to broker between
Module 2 (which observes markers in word_tracker) and Module 3 (the
activity-screen daemon). The contract these tests pin:

- cache_key derivation is deterministic and case-insensitive
- SEG_START events carry cache_key; cue/action events do not
- version increments on every record
- SSE emits initial event on connect when something was already recorded
- SSE emits new events in order when state advances
- SSE doesn't double-fire when state is unchanged
- Keep-alive comments fire during quiet periods

The Module-2 → Module-1 → Module-3 path matters because if cache_key
diverges between modules, screenshots get written under one key and
served from another → 404s everywhere.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from stream_orchestrator import http_server as hs
from stream_orchestrator.activity_state import (
    ActivityState,
    MarkerEvent,
    cache_key_for,
)


# ─── Pure derivation ───────────────────────────────────────────────────────


def test_cache_key_is_deterministic_across_calls():
    """If sha1 implementation changes or the prefix length changes, this
    is the canary."""
    k1 = cache_key_for("https://github.com/owner/repo")
    k2 = cache_key_for("https://github.com/owner/repo")
    assert k1 == k2
    assert len(k1) == 16
    assert all(c in "0123456789abcdef" for c in k1)


def test_cache_key_normalizes_case_and_whitespace():
    """Two URLs differing only by case or trim should produce the same
    key — markers may carry whitespace from upstream normalization quirks."""
    assert (
        cache_key_for("https://github.com/owner/repo")
        == cache_key_for("https://GITHUB.com/OWNER/REPO")
    )
    assert (
        cache_key_for("https://github.com/owner/repo")
        == cache_key_for("  https://github.com/owner/repo  ")
    )


def test_cache_key_distinct_for_distinct_repos():
    assert cache_key_for("https://github.com/a/b") != cache_key_for("https://github.com/c/d")


# ─── ActivityState recording semantics ─────────────────────────────────────


def test_initial_state_is_empty():
    s = ActivityState()
    assert s.last_event is None
    assert s.version == 0


def test_record_seg_start_attaches_cache_key():
    s = ActivityState()
    ev = s.record(
        marker_type="SEG_START",
        payload="owner/repo",
        repo_url="https://github.com/owner/repo",
        segment_id="abc",
    )
    assert isinstance(ev, MarkerEvent)
    assert ev.marker_type == "SEG_START"
    assert ev.cache_key == cache_key_for("https://github.com/owner/repo")
    assert ev.repo_url == "https://github.com/owner/repo"
    assert s.version == 1
    assert s.last_event is ev


def test_record_seg_end_omits_cache_key():
    """SEG_END has no repo context — the cache_key field must be None
    so the HTML knows not to swap the image."""
    s = ActivityState()
    ev = s.record(
        marker_type="SEG_END",
        payload=None,
        repo_url=None,
        segment_id="abc",
    )
    assert ev.marker_type == "SEG_END"
    assert ev.cache_key is None
    assert ev.repo_url is None
    assert s.version == 1


def test_record_cue_event_passes_payload_without_cache_key():
    """Generic browser cues are not repo screenshot swaps. Module 1 should
    broker them without inventing cache keys or interpreting payload JSON."""
    s = ActivityState()
    ev = s.record(
        marker_type="CUE",
        payload='{"op":"highlight","target":"pricing limits column"}',
        repo_url=None,
        segment_id="abc",
    )

    assert ev.marker_type == "CUE"
    assert ev.payload == '{"op":"highlight","target":"pricing limits column"}'
    assert ev.cache_key is None
    assert s.version == 1


def test_record_increments_version_monotonically():
    s = ActivityState()
    for i in range(5):
        s.record(
            marker_type="SEG_START",
            payload=f"o/r{i}",
            repo_url=f"https://github.com/o/r{i}",
            segment_id=f"seg{i}",
        )
    assert s.version == 5


def test_record_keeps_latest_snapshot_and_ordered_buffer():
    s = ActivityState()
    s.record(marker_type="SEG_START", payload="o/r1", repo_url="https://github.com/o/r1", segment_id="s1")
    s.record(marker_type="SEG_START", payload="o/r2", repo_url="https://github.com/o/r2", segment_id="s2")
    assert s.last_event.segment_id == "s2"
    assert [item.event.segment_id for item in s.recent_events(limit=2)] == ["s1", "s2"]
    assert s.last_event.payload == "o/r2"
    assert [item.event.segment_id for item in s.events_after(0)] == ["s1", "s2"]


def test_record_caps_ordered_buffer():
    s = ActivityState(max_events=2)
    for i in range(4):
        s.record(marker_type="CUE", payload=f'{{"op":"wait","value":"{i}"}}', repo_url=None, segment_id=f"s{i}")

    assert [item.event.segment_id for item in s.events_after(0)] == ["s2", "s3"]
    assert s.last_event.segment_id == "s3"


def test_marker_event_payload_shape():
    """The dict shape lands directly in the SSE data: field. If the HTML
    expects different field names, this test fails."""
    s = ActivityState()
    ev = s.record(
        marker_type="SEG_START",
        payload="owner/repo",
        repo_url="https://github.com/owner/repo",
        segment_id="abc",
    )
    payload = ev.to_payload()
    assert set(payload.keys()) == {
        "marker_type", "payload", "repo_url", "segment_id", "cache_key", "at_wall_ms",
    }
    assert payload["marker_type"] == "SEG_START"
    assert payload["cache_key"] is not None


# ─── SSE generator behavior ────────────────────────────────────────────────


async def _collect_until(gen, *, predicate, timeout_sec: float = 2.0) -> list[str]:
    frames: list[str] = []
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        try:
            frame = await asyncio.wait_for(gen.__anext__(), timeout=remaining)
        except TimeoutError:
            return frames
        frames.append(frame)
        if predicate(frames):
            return frames
    return frames


def _segment_change_payloads(frames: list[str]) -> list[dict]:
    payloads = []
    for f in frames:
        if "event: segment_change" not in f:
            continue
        for line in f.splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[len("data: "):]))
    return payloads


@pytest.mark.asyncio
async def test_sse_emits_initial_event_if_marker_already_recorded():
    """If Module 1 has already seen a SEG_START before the activity HTML
    page loads, the page must get caught up on connect. Otherwise a
    refresh during a segment shows a blank screen until the next
    SEG_START arrives."""
    s = ActivityState()
    s.record(
        marker_type="SEG_START",
        payload="owner/repo",
        repo_url="https://github.com/owner/repo",
        segment_id="initial",
    )

    gen = hs._activity_segments_sse(s)
    frames = await _collect_until(
        gen,
        predicate=lambda fs: any("segment_change" in f for f in fs),
    )

    payloads = _segment_change_payloads(frames)
    assert len(payloads) == 1
    assert payloads[0]["segment_id"] == "initial"
    assert payloads[0]["cache_key"] == cache_key_for("https://github.com/owner/repo")


@pytest.mark.asyncio
async def test_sse_emits_on_new_marker_after_initial():
    """Connect with no state → marker arrives → event fires."""
    s = ActivityState()
    gen = hs._activity_segments_sse(s)
    task = asyncio.create_task(
        _collect_until(
            gen,
            predicate=lambda fs: any("segment_change" in f for f in fs),
        )
    )
    await asyncio.sleep(0.05)

    # Now record a marker. The generator should pick it up within one
    # poll cycle (~500ms).
    s.record(
        marker_type="SEG_START",
        payload="o/r",
        repo_url="https://github.com/o/r",
        segment_id="late",
    )
    frames = await task
    payloads = _segment_change_payloads(frames)
    assert len(payloads) == 1
    assert payloads[0]["segment_id"] == "late"


@pytest.mark.asyncio
async def test_sse_emits_multiple_markers_recorded_in_one_poll_window():
    """Browser cues are commands, not state. If two markers arrive before
    the SSE loop wakes up, both must reach the subscriber in order."""
    s = ActivityState()
    gen = hs._activity_segments_sse(s)
    task = asyncio.create_task(
        _collect_until(
            gen,
            predicate=lambda fs: len(_segment_change_payloads(fs)) >= 2,
            timeout_sec=2.0,
        )
    )
    await asyncio.sleep(0.05)

    s.record(marker_type="CUE", payload='{"op":"point","target":"Search box"}', repo_url=None, segment_id="first")
    s.record(marker_type="CUE", payload='{"op":"click","target":"Pricing nav"}', repo_url=None, segment_id="second")

    frames = await task
    payloads = _segment_change_payloads(frames)
    assert [p["segment_id"] for p in payloads] == ["first", "second"]


@pytest.mark.asyncio
async def test_sse_does_not_double_emit_when_state_unchanged():
    """The poll loop must compare version, not just last_event identity.
    Across multiple poll cycles with no record() call, exactly one
    event fires."""
    s = ActivityState()
    s.record(
        marker_type="SEG_START",
        payload="o/r",
        repo_url="https://github.com/o/r",
        segment_id="once",
    )
    gen = hs._activity_segments_sse(s)
    frames = await _collect_until(
        gen,
        predicate=lambda fs: False,  # drain until timeout
        timeout_sec=1.5,
    )
    assert len(_segment_change_payloads(frames)) == 1


@pytest.mark.asyncio
async def test_sse_emits_segment_change_with_seg_end_after_seg_start():
    """SEG_END events also propagate (the HTML uses them to know when to
    hold the current view — though v1 doesn't render anything different,
    Module 3 may use them to release Playwright pages)."""
    s = ActivityState()
    s.record(
        marker_type="SEG_START",
        payload="o/r",
        repo_url="https://github.com/o/r",
        segment_id="open",
    )
    gen = hs._activity_segments_sse(s)

    # Drain initial event.
    init = await _collect_until(
        gen,
        predicate=lambda fs: any("segment_change" in f for f in fs),
    )
    assert _segment_change_payloads(init)[0]["marker_type"] == "SEG_START"

    s.record(
        marker_type="SEG_END",
        payload=None,
        repo_url=None,
        segment_id="open",
    )
    def _has_seg_end(fs: list[str]) -> bool:
        ps = _segment_change_payloads(fs)
        return bool(ps) and ps[-1]["marker_type"] == "SEG_END"

    after = await _collect_until(gen, predicate=_has_seg_end)
    payloads = _segment_change_payloads(after)
    assert payloads[-1]["marker_type"] == "SEG_END"
    assert payloads[-1]["cache_key"] is None


@pytest.mark.asyncio
async def test_sse_emits_generic_cue_marker():
    """The browser executor will consume timed CUE events from the same
    stream as SEG_START/SEG_END, so the broker must not filter them out."""
    s = ActivityState()
    s.record(
        marker_type="CUE",
        payload='{"op":"click","target":"Pricing nav"}',
        repo_url=None,
        segment_id="cue-seg",
    )

    gen = hs._activity_segments_sse(s)
    frames = await _collect_until(
        gen,
        predicate=lambda fs: any("segment_change" in f for f in fs),
    )

    payloads = _segment_change_payloads(frames)
    assert payloads[0]["marker_type"] == "CUE"
    assert payloads[0]["payload"] == '{"op":"click","target":"Pricing nav"}'
    assert payloads[0]["cache_key"] is None


@pytest.mark.asyncio
async def test_sse_keepalive_fires_during_quiet_period():
    """Keep-alive comment (line starting with `:`) lands during quiet
    periods. Without these, OBS Browser Source CEF / intermediate
    proxies can close the connection."""
    s = ActivityState()
    saved = hs._ACTIVITY_SEGMENTS_KEEPALIVE_INTERVAL_SEC
    hs._ACTIVITY_SEGMENTS_KEEPALIVE_INTERVAL_SEC = 0.2
    try:
        gen = hs._activity_segments_sse(s)
        frames = await _collect_until(
            gen,
            predicate=lambda fs: any(f.startswith(":") for f in fs),
            timeout_sec=1.5,
        )
    finally:
        hs._ACTIVITY_SEGMENTS_KEEPALIVE_INTERVAL_SEC = saved
    keepalives = [f for f in frames if f.startswith(":")]
    assert len(keepalives) >= 1


@pytest.mark.asyncio
async def test_sse_exits_when_stop_event_is_set():
    s = ActivityState()
    stop_event = asyncio.Event()
    gen = hs._activity_segments_sse(s, stop_event=stop_event)

    stop_event.set()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(gen.__anext__(), timeout=0.5)


# ─── at_wall_ms plumbing (2026-06-01 timing fix #4) ─────────────────────────

def test_record_carries_at_wall_ms_through_to_payload() -> None:
    """The wall-clock fire instant from word_tracker must survive into the SSE
    payload so the browser pipeline can compute a real marker→exec lag (was
    lag_ms=?)."""
    st = ActivityState()
    ev = st.record(
        marker_type="CUE", payload='{"op":"point","target":"x"}',
        repo_url=None, segment_id="seg-1", at_wall_ms=1780328573043.0,
    )
    assert ev.at_wall_ms == 1780328573043.0
    assert ev.to_payload()["at_wall_ms"] == 1780328573043.0


def test_record_at_wall_ms_optional_defaults_none() -> None:
    st = ActivityState()
    ev = st.record(marker_type="VIEW", payload=None, repo_url=None, segment_id="s")
    assert ev.at_wall_ms is None
    assert ev.to_payload()["at_wall_ms"] is None
