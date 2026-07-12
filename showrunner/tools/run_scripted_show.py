"""Run the OBS-ready scripted browser show against Module 1."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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
from showrunner.events import EventType, StreamEvent
from showrunner.memory import compact_memory
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.scripted_show import expected_action_count, scripted_demo_plans
from showrunner.sse_client import subscribe_segments


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--event-log", default="/tmp/showrunner_scripted_show.sqlite", help="SQLite event-log path")
    parser.add_argument("--marker-log", default="/tmp/showrunner_scripted_show_markers.jsonl", help="WordTracker marker JSONL path")
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument(
        "--browser-channel",
        default=os.environ.get("SHOWRUNNER_BROWSER_CHANNEL", "auto"),
        help="'auto' uses Google Chrome for headed runs and bundled Chromium for headless tests.",
    )
    parser.add_argument("--viewport-width", type=int, default=1920)
    parser.add_argument("--viewport-height", type=int, default=1080)
    parser.add_argument("--timeout-sec", type=float, default=420.0)
    parser.add_argument("--segments", type=int, default=1, help="How many scripted segments to run")
    return parser


def _resolve_browser_channel(value: str | None, *, headed: bool) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"", "none", "bundled", "chromium"}:
        return None
    if normalized == "auto":
        return "chrome" if headed else None
    return value.strip()


async def _amain() -> int:
    args = _parser().parse_args()
    plans = scripted_demo_plans()[: max(1, min(args.segments, len(scripted_demo_plans())))]
    target_actions = expected_action_count(plans)
    event_log_path = Path(args.event_log)
    marker_log_path = Path(args.marker_log)
    for path in (event_log_path, marker_log_path):
        if path.exists():
            path.unlink()

    event_log = EventLog(event_log_path)
    event_log.open()
    event_log.append(StreamEvent(type=EventType.SHOW_STARTED, payload={"mode": "scripted", "segments": len(plans)}))

    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=args.orchestrator, marker_events_log_path=marker_log_path),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")
    started_at = time.monotonic()

    try:
        async with BrowserExecutor(
            BrowserExecutorConfig(
                headless=not args.headed,
                browser_channel=_resolve_browser_channel(args.browser_channel, headed=args.headed),
                viewport_width=args.viewport_width,
                viewport_height=args.viewport_height,
                use_native_viewport=False,
            )
        ) as executor:
            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=args.orchestrator):
                    await pipeline.handle_event(event)
                    if len(event_log.by_type(EventType.BROWSER_ACTION, limit=target_actions)) >= target_actions:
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
                for index, plan in enumerate(plans, start=1):
                    commit = runtime.accept_plan(plan, segment_id=f"scripted-demo-{index}")
                    if not commit.accepted:
                        raise RuntimeError(commit.reason)

                pushed = 0
                runtime_status = None
                while pushed < len(plans) and time.monotonic() - started_at < args.timeout_sec:
                    runtime_status = await runtime.status()
                    result = await runtime.push_next_if_needed()
                    if result.pushed:
                        pushed += 1
                    await asyncio.sleep(2.0)
                if pushed < len(plans):
                    raise RuntimeError(f"only pushed {pushed}/{len(plans)} segments before timeout")

            await asyncio.wait_for(browser_task, timeout=max(5.0, args.timeout_sec - (time.monotonic() - started_at)))
            screenshot = Path("/tmp/showrunner_scripted_show.png")
            await executor.screenshot(screenshot)

        marker_lines = marker_log_path.read_text(encoding="utf-8").splitlines() if marker_log_path.exists() else []
        actions = event_log.by_type(EventType.BROWSER_ACTION, limit=target_actions)
        memory = compact_memory(event_log, current_state="Completed the scripted browser show.")
        output = {
            "ok": len(actions) >= target_actions and len(marker_lines) >= target_actions,
            "segments": len(plans),
            "target_actions": target_actions,
            "browser_actions": len(actions),
            "marker_events": len(marker_lines),
            "elapsed_sec": round(time.monotonic() - started_at, 2),
            "runtime_status": runtime_status.to_payload() if runtime_status is not None else None,
            "memory_recent": memory.recent_summary,
            "event_log": str(event_log_path),
            "marker_log": str(marker_log_path),
            "screenshot": str(screenshot),
        }
        print(json.dumps(output, indent=2))
        return 0 if output["ok"] else 1
    finally:
        word_tracker.stop()
        await word_tracker.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        event_log.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
