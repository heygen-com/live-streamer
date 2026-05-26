"""Run one planner-driven browser scene against Module 1."""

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
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.llm_scene_planner import AnthropicSceneClient, FailoverScenePlanner, LLMScenePlanner, ScenePlannerContext
from showrunner.memory import PromptMemory, compact_memory
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.safe_fallback import ViewportSafeFallbackSceneClient
from showrunner.scripted_show import demo_surface_uri
from showrunner.sse_client import subscribe_segments


class FakeSceneClient:
    def __init__(self, *, url: str):
        self._url = url

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        del system, messages
        return json.dumps({
            "url": self._url,
            "topic": "live research desk",
            "highlight": "Realtime Path",
            "source_label": "autonomous_fake",
            "desired_type_target": "css=#topic-box",
            "desired_type_value": "autonomous loop",
        })

    async def aclose(self) -> None:
        return None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--initial-url", default=demo_surface_uri(), help="URL to scout before asking the planner")
    parser.add_argument("--fallback-url", default="https://docs.github.com", help="Safe fallback URL for blocked pages")
    parser.add_argument("--event-log", default="/tmp/showrunner_autonomous_scene.sqlite", help="SQLite event-log path")
    parser.add_argument("--marker-log", default="/tmp/showrunner_autonomous_scene_markers.jsonl", help="WordTracker marker JSONL path")
    parser.add_argument("--screenshot", default="/tmp/showrunner_autonomous_scene.png", help="Final screenshot path")
    parser.add_argument("--real-llm", action="store_true", help="Call Anthropic instead of the deterministic fake planner")
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument(
        "--browser-channel",
        default=os.environ.get("SHOWRUNNER_BROWSER_CHANNEL", "auto"),
        help="'auto' uses Google Chrome for headed runs and bundled Chromium for headless tests.",
    )
    parser.add_argument("--viewport-width", type=int, default=1920)
    parser.add_argument("--viewport-height", type=int, default=1080)
    parser.add_argument("--timeout-sec", type=float, default=420.0)
    parser.add_argument("--no-llm-fallback", action="store_true", help="Fail instead of using the deterministic fallback scene")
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
    event_log_path = Path(args.event_log)
    marker_log_path = Path(args.marker_log)
    screenshot_path = Path(args.screenshot)
    for path in (event_log_path, marker_log_path):
        if path.exists():
            path.unlink()

    event_log = EventLog(event_log_path)
    event_log.open()
    segment_id = f"autonomous-scene-{int(time.time() * 1000)}"
    event_log.append(
        StreamEvent(type=EventType.SHOW_STARTED, segment_id=segment_id, payload={"mode": "autonomous_scene", "real_llm": args.real_llm})
    )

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
            await executor.execute(BrowserCue(op="navigate", target=args.initial_url))
            page = await executor.snapshot()

            if args.real_llm:
                primary = LLMScenePlanner(client=AnthropicSceneClient.from_env())
                fallback = LLMScenePlanner(client=ViewportSafeFallbackSceneClient())
                planner = primary if args.no_llm_fallback else FailoverScenePlanner(primary=primary, fallback=fallback)
            else:
                planner = LLMScenePlanner(client=FakeSceneClient(url=args.initial_url))
            try:
                scene = await planner.plan_next_scene(
                    ScenePlannerContext(
                        page=page,
                        fallback_url=args.fallback_url,
                        memory=PromptMemory(
                            current_state="Running one autonomous browser scene.",
                            recent_summary="The avatar can sync word markers to browser actions.",
                            long_summary="Use bounded autonomy. Switch source on blockers.",
                            durable_rules="Never bypass CAPTCHA, login, payment, or social posting flows.",
                        ),
                    )
                )
            finally:
                await planner.aclose()
            if scene.used_fallback:
                event_log.append(
                    StreamEvent(
                        type=EventType.ERROR,
                        payload={"kind": "llm_scene_planner_fallback", "reason": scene.fallback_reason},
                    )
                )

            target_actions = len(scene.plan.cues)
            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                if target_actions == 0:
                    return
                async for event in subscribe_segments(orchestrator_base_url=args.orchestrator):
                    if event.get("segment_id") != segment_id:
                        continue
                    await pipeline.handle_event(event)
                    if len(_events_for_segment(event_log, EventType.BROWSER_ACTION, segment_id)) >= target_actions:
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
                commit = runtime.accept_plan(scene.plan, segment_id=segment_id)
                if not commit.accepted:
                    raise RuntimeError(commit.reason)

                pushed = False
                runtime_status = None
                while not pushed and time.monotonic() - started_at < args.timeout_sec:
                    runtime_status = await runtime.status()
                    result = await runtime.push_next_if_needed()
                    pushed = result.pushed
                    if not pushed:
                        await asyncio.sleep(2.0)
                if not pushed:
                    raise RuntimeError("autonomous scene was not pushed before timeout")

            if target_actions > 0:
                await asyncio.wait_for(browser_task, timeout=max(5.0, args.timeout_sec - (time.monotonic() - started_at)))
            await executor.screenshot(screenshot_path)

        marker_lines = marker_log_path.read_text(encoding="utf-8").splitlines() if marker_log_path.exists() else []
        actions = _events_for_segment(event_log, EventType.BROWSER_ACTION, segment_id)
        memory = compact_memory(event_log, current_state=f"Completed autonomous scene {segment_id}.")
        output = {
            "ok": len(actions) >= target_actions and len(marker_lines) >= target_actions,
            "segment_id": segment_id,
            "target_actions": target_actions,
            "browser_actions": len(actions),
            "marker_events": len(marker_lines),
            "elapsed_sec": round(time.monotonic() - started_at, 2),
            "planned_title": scene.plan.title,
            "planned_narration": scene.plan.narration,
            "runtime_status": runtime_status.to_payload() if runtime_status is not None else None,
            "memory_recent": memory.recent_summary,
            "used_fallback": scene.used_fallback,
            "fallback_reason": scene.fallback_reason,
            "raw_response": scene.raw_response,
            "event_log": str(event_log_path),
            "marker_log": str(marker_log_path),
            "screenshot": str(screenshot_path),
        }
        print(json.dumps(output, indent=2))
        return 0 if output["ok"] else 1
    finally:
        word_tracker.stop()
        await word_tracker.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        event_log.close()


def _events_for_segment(event_log: EventLog, event_type: EventType, segment_id: str) -> list[dict]:
    return [event for event in event_log.by_type(event_type, limit=200) if event.get("segment_id") == segment_id]


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
