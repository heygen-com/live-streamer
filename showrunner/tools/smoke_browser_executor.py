"""Run a local Playwright smoke test against the debug browser fixture."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig, execute_cues
from showrunner.cues import BrowserCue


async def _amain() -> int:
    root = Path(__file__).resolve().parent.parent
    fixture = root / "debug" / "browser_fixture.html"
    screenshot = Path("/tmp/showrunner_browser_smoke.png")

    cues = [
        BrowserCue(op="navigate", target=fixture.as_uri()),
        BrowserCue(op="highlight", target="Pricing limits column"),
        BrowserCue(op="point", target="Search box"),
        BrowserCue(op="type", target="css=#search-box", value="heygen realtime avatar"),
        BrowserCue(op="click", target="Pricing nav"),
        BrowserCue(op="scroll", value="down"),
        BrowserCue(op="highlight", target="Bottom section"),
    ]

    async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
        results = await execute_cues(executor, cues)
        clicked = await executor.page.evaluate("() => document.body.dataset.clicked || ''")
        typed = await executor.page.locator("#search-box").input_value()
        await executor.screenshot(screenshot)

    print(json.dumps({
        "results": [r.__dict__ for r in results],
        "clicked": clicked,
        "typed": typed,
        "screenshot": str(screenshot),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
