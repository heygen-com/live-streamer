"""Run one real-canary showrunner segment against a running Module 1.

Prereq: `stream_orchestrator` is already running and has reached a streaming
session. This does not create HeyGen sessions itself.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from script_producer.word_tracker import WordTracker

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.commit_queue import CommitQueue, PlannedSegment
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import parse_segment_plan
from showrunner.sse_client import subscribe_segments


async def _amain() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765")
    parser.add_argument("--timeout-sec", type=float, default=150.0)
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    fixture = root / "debug" / "browser_fixture.html"
    screenshot = Path("/tmp/showrunner_real_loop.png")
    event_db = Path("/tmp/showrunner_real_loop.sqlite")
    marker_log = Path("/tmp/showrunner_real_loop_markers.jsonl")
    for path in (event_db, marker_log):
        if path.exists():
            path.unlink()

    event_log = EventLog(event_db)
    event_log.open()
    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=args.orchestrator, marker_events_log_path=marker_log),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")
    started_at = time.monotonic()
    push_result = None

    try:
        async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=args.orchestrator):
                    await pipeline.handle_event(event)
                    if len(event_log.by_type(EventType.BROWSER_ACTION, limit=10)) >= 3:
                        return

            browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")

            async def on_segment_pushed(segment: PlannedSegment) -> None:
                await word_tracker.set_active_segment(
                    segment_id=segment.segment_id,
                    stripped_text=segment.compiled.word_tracking_text,
                    markers_json=segment.compiled.markers_json(),
                    repo_url=None,
                )

            async with ProducerClient(base_url=args.orchestrator) as producer:
                runtime = ShowrunnerRuntime(
                    queue=CommitQueue(event_log=event_log),
                    producer=producer,
                    on_segment_pushed=on_segment_pushed,
                )
                plan = parse_segment_plan(
                    json.dumps({
                        "title": "Real canary loop",
                        "narration": (
                            "Quartz signal vector starts now. I am opening the browser fixture. "
                            "Next I will type real canary loop, then highlight the pricing limits column."
                        ),
                        "cues": [
                            {"anchor": "opening", "op": "navigate", "target": fixture.as_uri()},
                            {
                                "anchor": "type real canary loop",
                                "op": "type",
                                "target": "css=#search-box",
                                "value": "real canary loop",
                            },
                            {"anchor": "pricing limits column", "op": "highlight", "target": "Pricing limits column"},
                        ],
                    })
                )
                commit = runtime.accept_plan(plan, segment_id="real-canary-loop")
                if not commit.accepted:
                    raise RuntimeError(commit.reason)

                while time.monotonic() - started_at < args.timeout_sec:
                    push_result = await runtime.push_next_if_needed()
                    if push_result.pushed:
                        break
                    await asyncio.sleep(2.0)
                if push_result is None or not push_result.pushed:
                    raise RuntimeError(f"segment was not pushed before timeout; last={push_result}")

            await asyncio.wait_for(browser_task, timeout=max(5.0, args.timeout_sec - (time.monotonic() - started_at)))
            typed = await executor.page.locator("#search-box").input_value()
            await executor.screenshot(screenshot)

        marker_lines = marker_log.read_text(encoding="utf-8").splitlines() if marker_log.exists() else []
        actions = event_log.by_type(EventType.BROWSER_ACTION, limit=10)
        if typed != "real canary loop":
            raise RuntimeError(f"browser type action failed: {typed!r}")
        if len(marker_lines) < 3:
            raise RuntimeError(f"expected at least 3 fired markers, got {len(marker_lines)}")

        print(json.dumps({
            "typed": typed,
            "browser_actions": len(actions),
            "marker_events": len(marker_lines),
            "pushed_after_sec": round(time.monotonic() - started_at, 2),
            "screenshot": str(screenshot),
            "event_log": str(event_db),
            "marker_log": str(marker_log),
        }, indent=2))
        return 0
    finally:
        word_tracker.stop()
        await word_tracker.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        event_log.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
