"""Smoke test the orchestrator `/activity/segments` SSE bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from typing import Any

import httpx

from showrunner.sse_client import subscribe_segments


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--timeout-sec", type=float, default=5.0)
    return parser


async def _amain() -> int:
    args = _parser().parse_args()
    prefix = f"bridge-{int(time.time() * 1000)}"
    expected_ids = [f"{prefix}-first", f"{prefix}-second"]
    seen: list[dict[str, Any]] = []

    async def consume() -> None:
        async for event in subscribe_segments(
            orchestrator_base_url=args.orchestrator,
            initial_backoff_sec=0.1,
            max_backoff_sec=0.2,
        ):
            if event.get("segment_id") in expected_ids:
                seen.append(event)
            if [event.get("segment_id") for event in seen] == expected_ids:
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.35)

    async with httpx.AsyncClient(timeout=5.0) as client:
        for segment_id, payload in [
            (expected_ids[0], {"op": "point", "target": "Search box"}),
            (expected_ids[1], {"op": "click", "target": "Pricing nav"}),
        ]:
            response = await client.post(
                f"{args.orchestrator.rstrip('/')}/producer/marker_fired",
                json={
                    "marker_type": "CUE",
                    "payload": json.dumps(payload),
                    "repo_url": None,
                    "segment_id": segment_id,
                },
            )
            response.raise_for_status()

    await asyncio.wait_for(task, timeout=args.timeout_sec)
    print(json.dumps({"expected_ids": expected_ids, "seen": seen}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
