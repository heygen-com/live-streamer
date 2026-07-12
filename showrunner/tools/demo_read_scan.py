"""Headed demo of the `read_scan` cursor op — WATCH the avatar "read" a repo.

Usage (from the showrunner/ dir):
    uv run python -m tools.demo_read_scan
    uv run python -m tools.demo_read_scan https://github.com/owner/name [more urls...]

Launches a real headed Chrome with the SAME executor + overlay cursor as the
live show, navigates to each repo, and runs `read_scan` so you can see exactly
what the reading motion looks like (cursor sweeps left→right across each text
line, top-to-bottom down the README). Prints the result detail (`scanned:N` vs
`scan_fallback`) so you can tell whether it found readable lines or drifted.
Ctrl-C to quit.
"""
from __future__ import annotations

import asyncio
import sys

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.cues import BrowserCue

_DEFAULT_REPOS = [
    "https://github.com/yikart/AiToEarn",
    "https://github.com/mattpocock/skills",
]


async def main() -> None:
    repos = sys.argv[1:] or _DEFAULT_REPOS
    async with BrowserExecutor(
        BrowserExecutorConfig(
            headless=False,
            browser_channel="chrome",
            use_native_viewport=False,   # fixed 1920x1080 OBS viewport, like the live show
            viewport_width=1920,
            viewport_height=1080,
        )
    ) as ex:
        await ex.start()
        for url in repos:
            print(f"\n→ navigate {url}")
            await ex.execute(BrowserCue(op="navigate", target=url))
            await ex.page.wait_for_timeout(1800)  # let GitHub render the README
            print("  read_scan — watch the cursor read down the page...")
            res = await ex.execute(BrowserCue(op="read_scan", value="5000"))
            print(f"  result: ok={res.ok} detail={res.detail!r}")
            await ex.page.wait_for_timeout(2500)
        print("\nDone — browser stays open 25s so you can look. Ctrl-C to quit.")
        await ex.page.wait_for_timeout(25_000)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
