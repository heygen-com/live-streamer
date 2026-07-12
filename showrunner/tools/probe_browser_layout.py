"""Probe the visible browser layout contract used by the showrunner.

This is a quick operator/debug tool. It launches the same BrowserExecutor as
the live show, captures one viewport screenshot, and prints the actual page
dimensions Chrome reports.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import struct
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.cues import BrowserCue
from tools.run_autonomous_loop import _LAYOUT_PRESETS, _resolve_browser_channel


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial-url", default="https://github.com/trending")
    parser.add_argument("--screenshot", default="/tmp/showrunner_browser_layout.png")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument("--native-viewport", action="store_true", help="Use Chrome's OS-native inner viewport.")
    parser.add_argument("--layout-preset", choices=tuple(_LAYOUT_PRESETS), default=os.environ.get("SHOWRUNNER_LAYOUT_PRESET", "obs-1080p"))
    parser.add_argument("--viewport-width", type=int, default=None)
    parser.add_argument("--viewport-height", type=int, default=None)
    parser.add_argument("--browser-channel", default=os.environ.get("SHOWRUNNER_BROWSER_CHANNEL", "auto"))
    parser.add_argument("--wait-ms", type=int, default=750)
    return parser


def _resolve_viewport(args: argparse.Namespace) -> tuple[int, int]:
    preset_width, preset_height = _LAYOUT_PRESETS.get(args.layout_preset, _LAYOUT_PRESETS["obs-1080p"])
    return int(args.viewport_width or preset_width), int(args.viewport_height or preset_height)


def _png_size(path: Path) -> dict[str, int] | None:
    try:
        with path.open("rb") as f:
            header = f.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width, height = struct.unpack(">II", header[16:24])
    return {"width": int(width), "height": int(height)}


async def _amain() -> int:
    args = _parser().parse_args()
    headed = args.headed or args.fullscreen
    viewport_width, viewport_height = _resolve_viewport(args)
    screenshot_path = Path(args.screenshot)
    config = BrowserExecutorConfig(
        headless=not headed,
        browser_channel=_resolve_browser_channel(args.browser_channel, headed=headed),
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        use_native_viewport=bool(args.native_viewport) if headed else False,
        start_maximized=args.fullscreen,
    )
    async with BrowserExecutor(config) as executor:
        await executor.execute(BrowserCue(op="navigate", target=args.initial_url))
        if args.wait_ms > 0:
            await executor.page.wait_for_timeout(args.wait_ms)
        viewport = await executor.viewport_size()
        metrics = await executor.page.evaluate(
            """
            () => ({
              innerWidth: window.innerWidth,
              innerHeight: window.innerHeight,
              outerWidth: window.outerWidth,
              outerHeight: window.outerHeight,
              devicePixelRatio: window.devicePixelRatio,
              screenWidth: window.screen.width,
              screenHeight: window.screen.height,
              availWidth: window.screen.availWidth,
              availHeight: window.screen.availHeight,
              visualViewportWidth: window.visualViewport ? window.visualViewport.width : null,
              visualViewportHeight: window.visualViewport ? window.visualViewport.height : null
            })
            """
        )
        await executor.screenshot(screenshot_path)

    report = {
        "ok": True,
        "headed": headed,
        "native_viewport": bool(args.native_viewport) if headed else False,
        "layout_preset": args.layout_preset,
        "configured_viewport": {"width": viewport_width, "height": viewport_height},
        "executor_viewport": viewport,
        "browser_metrics": metrics,
        "screenshot": str(screenshot_path),
        "screenshot_size": _png_size(screenshot_path),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
