"""Smoke test orchestrator CUE markers through the browser pipeline."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.sse_client import subscribe_segments


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--timeout-sec", type=float, default=8.0)
    return parser


async def _amain() -> int:
    args = _parser().parse_args()
    root = Path(__file__).resolve().parent.parent
    fixture = root / "debug" / "browser_fixture.html"
    screenshot = Path("/tmp/showrunner_pipeline_bridge.png")
    db_path = Path("/tmp/showrunner_pipeline_bridge.sqlite")
    if db_path.exists():
        db_path.unlink()

    prefix = f"pipeline-{int(time.time() * 1000)}"
    expected_ids = [f"{prefix}-navigate", f"{prefix}-type", f"{prefix}-click"]
    typed_value = f"showrunner {prefix}"
    handled: list[str] = []

    event_log = EventLog(db_path)
    event_log.open()
    try:
        async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def consume() -> None:
                async for event in subscribe_segments(
                    orchestrator_base_url=args.orchestrator,
                    initial_backoff_sec=0.1,
                    max_backoff_sec=0.2,
                ):
                    segment_id = event.get("segment_id")
                    if segment_id not in expected_ids:
                        continue
                    if await pipeline.handle_event(event):
                        handled.append(segment_id)
                    if handled == expected_ids:
                        return

            task = asyncio.create_task(consume())
            await asyncio.sleep(0.35)

            await _post_cues(
                orchestrator=args.orchestrator,
                cues=[
                    (expected_ids[0], {"op": "navigate", "target": fixture.as_uri()}),
                    (expected_ids[1], {"op": "type", "target": "css=#search-box", "value": typed_value}),
                    (expected_ids[2], {"op": "click", "target": "Pricing nav"}),
                ],
            )

            await asyncio.wait_for(task, timeout=args.timeout_sec)
            clicked = await executor.page.evaluate("() => document.body.dataset.clicked || ''")
            typed = await executor.page.locator("#search-box").input_value()
            await executor.screenshot(screenshot)

        actions = event_log.by_type(EventType.BROWSER_ACTION)
        if handled != expected_ids:
            raise RuntimeError(f"handled wrong events: {handled}")
        if clicked != "pricing":
            raise RuntimeError(f"click did not land: {clicked!r}")
        if typed != typed_value:
            raise RuntimeError(f"type did not land: {typed!r}")

        print(json.dumps({
            "handled": handled,
            "action_count": len(actions),
            "typed": typed,
            "clicked": clicked,
            "screenshot": str(screenshot),
            "event_log": str(db_path),
        }, indent=2))
    finally:
        event_log.close()
    return 0


async def _post_cues(*, orchestrator: str, cues: list[tuple[str, dict[str, Any]]]) -> None:
    async with httpx.AsyncClient(timeout=5.0) as client:
        for segment_id, payload in cues:
            response = await client.post(
                f"{orchestrator.rstrip('/')}/producer/marker_fired",
                json={
                    "marker_type": "CUE",
                    "payload": json.dumps(payload),
                    "repo_url": None,
                    "segment_id": segment_id,
                },
            )
            response.raise_for_status()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
