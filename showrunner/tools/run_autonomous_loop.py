"""Run the multi-scene autonomous browser-streamer loop against Module 1."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _load_env_from_neighbors() -> None:
    """Fall back to sibling-module .env files when the showrunner shell
    doesn't have ANTHROPIC_API_KEY exported. The showrunner deliberately
    doesn't own its own secrets; it borrows from the modules that already
    have keys provisioned. Existing env vars always win.
    """
    candidates = (
        _REPO_ROOT / "showrunner" / ".env",
        _REPO_ROOT / "script_producer" / ".env",
        _REPO_ROOT / "stream_orchestrator" / ".env",
    )
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_from_neighbors()

from script_producer.word_tracker import WordTracker

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig
from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.commit_queue import CommitQueue, PlannedSegment
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType, StreamEvent
from showrunner.idle_wander import IdleWander
from showrunner.llm_scene_planner import AnthropicSceneClient, FailoverScenePlanner, LLMScenePlanner
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.scripted_show import demo_surface_uri  # noqa: F401 - kept for explicit fall-back use
from showrunner.sse_client import subscribe_segments
from tools.run_autonomous_scene import FakeSceneClient


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument(
        "--initial-url",
        default="https://github.com/trending",
        help="URL to scout before the first plan. Default points at a real public page so the "
        "LLM has something concrete to browse. Pass file:// or a local URL for offline development.",
    )
    parser.add_argument("--fallback-url", default="https://docs.github.com", help="Safe fallback URL on blockers")
    parser.add_argument("--event-log", default="/tmp/showrunner_autonomous_loop.sqlite", help="SQLite event-log path")
    parser.add_argument("--marker-log", default="/tmp/showrunner_autonomous_loop_markers.jsonl", help="WordTracker marker JSONL path")
    parser.add_argument("--screenshot", default="/tmp/showrunner_autonomous_loop.png", help="Final screenshot path")
    parser.add_argument("--max-scenes", type=int, default=3, help="Stop cleanly after this many completed scenes (0 for unbounded)")
    parser.add_argument("--timeout-sec", type=float, default=600.0, help="Hard wall-clock cap on the whole loop")
    parser.add_argument("--real-llm", action="store_true", help="Call Anthropic for the planner; fall back to fake on errors")
    parser.add_argument("--no-llm-fallback", action="store_true", help="Fail instead of using the deterministic fallback scene")
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument("--viewport-width", type=int, default=1280, help="Viewport + OS window width. 1280 fits laptops; 1920 for OBS.")
    parser.add_argument("--viewport-height", type=int, default=800, help="Viewport + OS window height. 800 fits laptops; 1080 for OBS.")
    parser.add_argument("--fullscreen", action="store_true", help="Maximize the Chromium window to fill the OS screen.")
    parser.add_argument("--compact-every", type=int, default=2, help="Compact memory after every N completed scenes")
    parser.add_argument("--idle-wander", action="store_true", help="Enable background idle gestures between planned cues.")
    parser.add_argument("--no-idle-wander", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-vision",
        action="store_true",
        help="Disable the per-scene page screenshot sent to the LLM. Saves ~$0.003/scene; the LLM has to plan blind from text alone.",
    )
    return parser


async def _amain() -> int:
    args = _parser().parse_args()
    # Stream progress to stderr so the operator sees what's happening
    # instead of staring at a blank terminal for 30s while Chromium boots
    # and the planner makes its first LLM call.
    logging.basicConfig(
        level=os.environ.get("SHOWRUNNER_LOG_LEVEL", "INFO"),
        format="%(asctime)s.%(msecs)03d %(name)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    # Quiet down noisy third-party libs at INFO level
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    event_log_path = Path(args.event_log)
    marker_log_path = Path(args.marker_log)
    screenshot_path = Path(args.screenshot)
    for path in (event_log_path, marker_log_path):
        if path.exists():
            path.unlink()

    event_log = EventLog(event_log_path)
    event_log.open()
    show_id = f"autonomous-loop-{int(time.time() * 1000)}"
    event_log.append(
        StreamEvent(
            type=EventType.SHOW_STARTED,
            segment_id=show_id,
            payload={"mode": "autonomous_loop", "real_llm": args.real_llm, "max_scenes": args.max_scenes},
        )
    )

    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=args.orchestrator, marker_events_log_path=marker_log_path),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")
    started_at = time.monotonic()
    report = None

    try:
        # On a 3456x2234 Retina MacBook the logical CSS resolution is ~1728x1117.
        # --fullscreen bumps the viewport up to that and asks Chromium to start maximized.
        if args.fullscreen:
            viewport_w = max(args.viewport_width, 1728)
            viewport_h = max(args.viewport_height, 1080)
        else:
            viewport_w = args.viewport_width
            viewport_h = args.viewport_height
        async with BrowserExecutor(
            BrowserExecutorConfig(
                headless=not args.headed,
                viewport_width=viewport_w,
                viewport_height=viewport_h,
                start_maximized=args.fullscreen,
            )
        ) as executor:
            await executor.execute(BrowserCue(op="navigate", target=args.initial_url))

            if args.real_llm:
                primary = LLMScenePlanner(client=AnthropicSceneClient.from_env())
                fallback = LLMScenePlanner(client=FakeSceneClient(url=args.initial_url))
                planner = primary if args.no_llm_fallback else FailoverScenePlanner(primary=primary, fallback=fallback)
            else:
                planner = LLMScenePlanner(client=FakeSceneClient(url=args.initial_url))

            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=args.orchestrator):
                    await pipeline.handle_event(event)

            browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")
            idle_wander = IdleWander(executor=executor) if args.idle_wander and not args.no_idle_wander else None
            if idle_wander is not None:
                idle_wander.start()

            async def on_segment_pushed(segment: PlannedSegment) -> None:
                await word_tracker.set_active_segment(
                    segment_id=segment.segment_id,
                    stripped_text=segment.compiled.spoken_text,
                    markers_json=segment.compiled.markers_json(),
                    repo_url=None,
                )

            try:
                async with ProducerClient(base_url=args.orchestrator) as producer:
                    runtime = ShowrunnerRuntime(
                        queue=CommitQueue(event_log=event_log),
                        producer=producer,
                        on_segment_pushed=on_segment_pushed,
                    )
                    loop = AutonomousLoop(
                        executor=executor,
                        planner=planner,
                        runtime=runtime,
                        event_log=event_log,
                        config=AutonomousLoopConfig(
                            max_scenes=args.max_scenes if args.max_scenes > 0 else None,
                            timeout_sec=args.timeout_sec if args.timeout_sec > 0 else None,
                            fallback_url=args.fallback_url,
                            memory_compact_every_n_scenes=max(1, args.compact_every),
                            vision_enabled=not args.no_vision,
                        ),
                    )
                    report = await loop.run()
            finally:
                await planner.aclose()
                if idle_wander is not None:
                    await idle_wander.stop()
                browser_task.cancel()
                await asyncio.gather(browser_task, return_exceptions=True)

            await executor.screenshot(screenshot_path)

        marker_lines = marker_log_path.read_text(encoding="utf-8").splitlines() if marker_log_path.exists() else []
        browser_actions = event_log.by_type(EventType.BROWSER_ACTION, limit=500)
        assert report is not None
        output = {
            "ok": report.ok,
            "stop_reason": report.stop_reason,
            "elapsed_sec": report.elapsed_sec,
            "scenes_completed": report.state.scenes_completed,
            "scenes_failed": report.state.scenes_failed,
            "browser_actions_total": len(browser_actions),
            "marker_events_total": len(marker_lines),
            "state": report.state.to_payload(),
            "runtime_status": report.runtime_status.to_payload() if report.runtime_status is not None else None,
            "memory_recent": report.memory_recent,
            "event_log": str(event_log_path),
            "marker_log": str(marker_log_path),
            "screenshot": str(screenshot_path),
            "show_id": show_id,
            "wall_elapsed_sec": round(time.monotonic() - started_at, 2),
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
