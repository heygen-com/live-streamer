"""Run the autonomous planner loop through a fake Module 1 server."""

from __future__ import annotations

import asyncio
import json
import sys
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
from showrunner.events import EventType
from showrunner.llm_scene_planner import LLMScenePlanner, ScenePlannerContext
from showrunner.memory import PromptMemory, compact_memory
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.scripted_show import demo_surface_uri
from showrunner.sse_client import subscribe_segments
from tools.run_autonomous_scene import FakeSceneClient
from tools.smoke_full_loop_fake import FakeOrchestrator


async def _amain() -> int:
    screenshot = Path("/tmp/showrunner_autonomous_loop_fake.png")
    event_db = Path("/tmp/showrunner_autonomous_loop_fake.sqlite")
    marker_log = Path("/tmp/showrunner_autonomous_loop_fake_markers.jsonl")
    for path in (event_db, marker_log):
        if path.exists():
            path.unlink()

    fake = FakeOrchestrator()
    base_url = await fake.start()
    event_log = EventLog(event_db)
    event_log.open()
    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=base_url, marker_events_log_path=marker_log),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")

    try:
        async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
            await executor.execute(BrowserCue(op="navigate", target=demo_surface_uri()))
            page = await executor.snapshot()
            planner = LLMScenePlanner(client=FakeSceneClient(url=demo_surface_uri()))
            scene = await planner.plan_next_scene(
                ScenePlannerContext(
                    page=page,
                    fallback_url="https://docs.github.com",
                    memory=PromptMemory(
                        current_state="Running the autonomous fake loop.",
                        recent_summary="The scripted loop already passed.",
                        long_summary="Use bounded autonomy.",
                        durable_rules="Never bypass blockers.",
                    ),
                )
            )
            await planner.aclose()
            target_actions = len(scene.plan.cues)

            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=base_url):
                    await pipeline.handle_event(event)
                    if len(event_log.by_type(EventType.BROWSER_ACTION, limit=target_actions)) >= target_actions:
                        return

            browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")
            await asyncio.sleep(0.4)

            async def on_segment_pushed(segment: PlannedSegment) -> None:
                await word_tracker.set_active_segment(
                    segment_id=segment.segment_id,
                    stripped_text=segment.compiled.word_tracking_text,
                    markers_json=segment.compiled.markers_json(),
                    repo_url=None,
                )

            async with ProducerClient(base_url=base_url) as producer:
                runtime = ShowrunnerRuntime(
                    queue=CommitQueue(event_log=event_log),
                    producer=producer,
                    on_segment_pushed=on_segment_pushed,
                )
                commit = runtime.accept_plan(scene.plan, segment_id="autonomous-fake-seg")
                if not commit.accepted:
                    raise RuntimeError(commit.reason)
                runtime_status = await runtime.status()
                push = await runtime.push_next_if_needed()
                if not push.pushed:
                    raise RuntimeError(push.reason)

            await asyncio.wait_for(browser_task, timeout=8.0)
            typed = await executor.page.locator("#topic-box").input_value()
            await executor.screenshot(screenshot)

        word_tracker.stop()
        await fake.aclose()
        await asyncio.wait_for(tracker_task, timeout=2.0)

        marker_lines = marker_log.read_text(encoding="utf-8").splitlines()
        actions = event_log.by_type(EventType.BROWSER_ACTION, limit=10)
        memory = compact_memory(event_log, current_state="Completed the fake autonomous browser loop.")
        event_log.close()
        if typed != "autonomous loop":
            raise RuntimeError(f"browser type action failed: {typed!r}")
        if len(marker_lines) < target_actions:
            raise RuntimeError(f"expected at least {target_actions} fired markers, got {len(marker_lines)}")

        print(json.dumps({
            "base_url": base_url,
            "typed": typed,
            "browser_actions": len(actions),
            "marker_events": len(marker_lines),
            "target_actions": target_actions,
            "planned_title": scene.plan.title,
            "runtime_status": runtime_status.to_payload(),
            "memory_recent": memory.recent_summary,
            "screenshot": str(screenshot),
            "event_log": str(event_db),
            "marker_log": str(marker_log),
        }, indent=2))
        return 0
    finally:
        word_tracker.stop()
        await fake.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        event_log.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
