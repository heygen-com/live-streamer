"""Probe the two gates that protect live sync:

1. Runway gate: showrunner must not push text while HeyGen runway is above
   the configured threshold.
2. Player-clock gate: browser cues must not fire until the HLS player clock
   reaches the word timestamp.

No HeyGen session is created. This is a deterministic developer proof for the
control logic around pacing and cue timing.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from script_producer import markers
from script_producer.word_tracker import WordTracker, _ActiveSegment

from showrunner.buffer_policy import BufferPolicy
from showrunner.commit_queue import CommitQueue
from showrunner.producer_client import ProducerAppendResult
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import SegmentPlan


class FakeProducer:
    def __init__(self, *, runway_sec: float, session_id: str | None = "session-1"):
        self.runway_sec = runway_sec
        self.session_id = session_id
        self.append_calls: list[dict[str, Any]] = []

    async def runway(self) -> dict[str, Any]:
        return {"runway_sec": self.runway_sec, "queue_depth_sentences": 0, "session_id": self.session_id}

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0) -> ProducerAppendResult:
        self.append_calls.append({"segment_id": segment.segment_id, "max_runway_sec": max_runway_sec})
        return ProducerAppendResult(
            accepted=True,
            runway_sec=self.runway_sec,
            queue_depth_sentences=0,
            sentences_enqueued=1,
            session_id=self.session_id,
        )


def _player_anchor(session_id: str, player_time_sec: float) -> dict[str, Any]:
    now_ms = time.time() * 1000.0
    return {
        "session_id": session_id,
        "wall_time_at_session_t0_ms": now_ms - player_time_sec * 1000.0,
        "sampled_at_wall_ms": now_ms,
        "sample_video_current_time_sec": player_time_sec,
    }


def _plan() -> SegmentPlan:
    return SegmentPlan(
        title="Sync probe",
        narration="Browser navigation should wait for the exact media clock before moving.",
        cues=[],
    )


async def _probe_runway_gate() -> dict[str, Any]:
    policy = BufferPolicy(heygen_push_below_sec=30.0)
    high_producer = FakeProducer(runway_sec=30.01)
    high_queue = CommitQueue(policy=policy)
    high_runtime = ShowrunnerRuntime(queue=high_queue, producer=high_producer, policy=policy)
    high_runtime.accept_plan(_plan(), segment_id="seg-high")
    high_result = await high_runtime.push_next_if_needed()

    low_producer = FakeProducer(runway_sec=30.0)
    low_queue = CommitQueue(policy=policy)
    low_runtime = ShowrunnerRuntime(queue=low_queue, producer=low_producer, policy=policy)
    low_runtime.accept_plan(_plan(), segment_id="seg-low")
    low_result = await low_runtime.push_next_if_needed()

    no_session_producer = FakeProducer(runway_sec=-5.0, session_id=None)
    no_session_queue = CommitQueue(policy=policy)
    no_session_runtime = ShowrunnerRuntime(queue=no_session_queue, producer=no_session_producer, policy=policy)
    no_session_runtime.accept_plan(_plan(), segment_id="seg-no-session")
    no_session_result = await no_session_runtime.push_next_if_needed()

    return {
        "threshold_sec": policy.heygen_push_below_sec,
        "above_threshold": {
            "runway_sec": high_producer.runway_sec,
            "pushed": high_result.pushed,
            "reason": high_result.reason,
            "append_calls": len(high_producer.append_calls),
        },
        "at_threshold": {
            "runway_sec": low_producer.runway_sec,
            "pushed": low_result.pushed,
            "reason": low_result.reason,
            "append_calls": len(low_producer.append_calls),
        },
        "no_session": {
            "runway_sec": no_session_producer.runway_sec,
            "pushed": no_session_result.pushed,
            "reason": no_session_result.reason,
            "append_calls": len(no_session_producer.append_calls),
        },
    }


async def _probe_player_clock_gate() -> dict[str, Any]:
    tracker = object.__new__(WordTracker)
    tracker._latest_anchor = None  # type: ignore[attr-defined]
    tracker._current_session_id = "session-a"  # type: ignore[attr-defined]
    tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    tracker._stop = asyncio.Event()  # type: ignore[attr-defined]
    fired: list[dict[str, Any]] = []

    def fire_marker(seg, marker, word_entry, *, scheduled_wall_ms=None, drift_ms=None, path=None):  # type: ignore[no-untyped-def]
        fired.append({
            "segment_id": seg.segment_id,
            "marker_type": marker.type,
            "word_start": word_entry.get("start"),
            "path": path,
            "drift_ms": drift_ms,
        })

    tracker._fire_marker = fire_marker  # type: ignore[attr-defined]
    seg = _ActiveSegment(
        segment_id="seg-clock",
        stripped_text="Navigate only when media clock reaches this word.",
        markers=[],
    )
    marker = markers.Marker(type="CUE", char_offset=0, payload='{"op":"navigate","target":"https://example.com"}')

    tracker._schedule_marker_fire(seg, marker, {"word": "Navigate", "start": 1.0, "end": 1.1})
    await asyncio.sleep(0.15)
    after_no_anchor = len(fired)

    tracker._latest_anchor = _player_anchor("session-a", 0.5)  # type: ignore[attr-defined]
    await asyncio.sleep(0.15)
    after_early_anchor = len(fired)

    tracker._latest_anchor = _player_anchor("session-a", 1.1)  # type: ignore[attr-defined]
    await asyncio.sleep(0.15)
    after_ready_anchor = len(fired)

    missing_timestamp_tracker = object.__new__(WordTracker)
    missing_timestamp_tracker._latest_anchor = tracker._latest_anchor  # type: ignore[attr-defined]
    missing_timestamp_tracker._current_session_id = "session-a"  # type: ignore[attr-defined]
    missing_timestamp_tracker._pending_marker_tasks = set()  # type: ignore[attr-defined]
    missing_timestamp_tracker._stop = asyncio.Event()  # type: ignore[attr-defined]
    missing_timestamp_tracker._fire_marker = fire_marker  # type: ignore[attr-defined]
    missing_timestamp_tracker._schedule_marker_fire(seg, marker, {"word": "Navigate"})

    for task in list(tracker._pending_marker_tasks):  # type: ignore[attr-defined]
        task.cancel()

    return {
        "marker_payload": marker.payload,
        "fires_after_no_anchor": after_no_anchor,
        "fires_after_anchor_below_target": after_early_anchor,
        "fires_after_anchor_at_target": after_ready_anchor,
        "missing_timestamp_tasks": len(missing_timestamp_tracker._pending_marker_tasks),  # type: ignore[attr-defined]
        "fired": fired,
    }


async def _amain() -> int:
    report = {
        "runway_gate": await _probe_runway_gate(),
        "player_clock_gate": await _probe_player_clock_gate(),
    }
    report["ok"] = (
        report["runway_gate"]["above_threshold"]["pushed"] is False
        and report["runway_gate"]["above_threshold"]["append_calls"] == 0
        and report["runway_gate"]["at_threshold"]["pushed"] is True
        and report["runway_gate"]["at_threshold"]["append_calls"] == 1
        and report["runway_gate"]["no_session"]["pushed"] is False
        and report["player_clock_gate"]["fires_after_no_anchor"] == 0
        and report["player_clock_gate"]["fires_after_anchor_below_target"] == 0
        and report["player_clock_gate"]["fires_after_anchor_at_target"] == 1
        and report["player_clock_gate"]["missing_timestamp_tasks"] == 0
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
