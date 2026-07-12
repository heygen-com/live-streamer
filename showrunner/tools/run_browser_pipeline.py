"""Run the showrunner browser pipeline against Module 1 activity markers."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.event_log import EventLog
from showrunner.sse_client import subscribe_segments


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orchestrator", default="http://127.0.0.1:8765", help="Module 1 base URL")
    parser.add_argument("--event-log", default="/tmp/showrunner_events.sqlite", help="SQLite event-log path")
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument(
        "--browser-channel",
        default=os.environ.get("SHOWRUNNER_BROWSER_CHANNEL", "auto"),
        help="'auto' uses Google Chrome for headed runs and bundled Chromium for headless tests.",
    )
    parser.add_argument("--slow-mo-ms", type=int, default=0, help="Playwright slow motion delay")
    parser.add_argument("--viewport-width", type=int, default=1280)
    parser.add_argument("--viewport-height", type=int, default=800)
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
    event_log = EventLog(Path(args.event_log))
    event_log.open()
    try:
        config = BrowserExecutorConfig(
            headless=not args.headed,
            browser_channel=_resolve_browser_channel(args.browser_channel, headed=args.headed),
            viewport_width=args.viewport_width,
            viewport_height=args.viewport_height,
            use_native_viewport=False,
            slow_mo_ms=args.slow_mo_ms,
        )
        async with BrowserExecutor(config) as executor:
            pipeline = BrowserPipeline(executor=executor, event_log=event_log)
            await pipeline.run(subscribe_segments(orchestrator_base_url=args.orchestrator))
    finally:
        event_log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
