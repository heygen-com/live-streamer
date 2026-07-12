"""Smoke the LLM browser-scene planner.

Default mode uses a deterministic fake model response. Pass --real to call the
Anthropic API using ANTHROPIC_API_KEY and SHOWRUNNER_LLM_MODEL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _load_env_from_neighbors() -> None:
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

from showrunner.browser_director import PageSnapshot
from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.cues import BrowserCue
from showrunner.llm_scene_planner import AnthropicSceneClient, LLMScenePlanner, ScenePlannerContext
from showrunner.memory import PromptMemory
from showrunner.segment_plan import compile_segment


class FakeSceneClient:
    async def complete(self, *, system: str, messages: list[dict]) -> str:
        del system, messages
        return json.dumps({
            "url": "https://playwright.dev/docs/locators",
            "topic": "Playwright locators",
            "highlight": "Locators",
            "source_label": "smoke_fake",
        })

    async def aclose(self) -> None:
        return None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="Call Anthropic instead of the deterministic fake client")
    parser.add_argument("--url", default="https://playwright.dev/docs/locators")
    parser.add_argument("--title", default="Locators | Playwright")
    parser.add_argument("--text", default="Locators are the central piece of Playwright's auto-waiting and retry-ability.")
    parser.add_argument("--fallback-url", default="https://docs.github.com")
    parser.add_argument("--scout-first", action="store_true", help="Exercise scout_next_page() before authoring the scene")
    parser.add_argument("--browser-observe", action="store_true", help="Open the selected URL in Playwright and author from the actual page snapshot")
    parser.add_argument("--headed", action="store_true", help="Show the browser window during --browser-observe")
    parser.add_argument("--screenshot", default="/tmp/showrunner_llm_scene_planner_smoke.png")
    return parser


async def _amain() -> int:
    args = _parser().parse_args()
    page = PageSnapshot(
        url=args.url,
        title=args.title,
        visible_text=args.text,
        visible_buttons=("Docs", "Search"),
    )
    client = AnthropicSceneClient.from_env() if args.real else FakeSceneClient()
    planner = LLMScenePlanner(client=client)
    scout = None
    observed_screenshot = None
    try:
        context = ScenePlannerContext(
            page=page,
            fallback_url=args.fallback_url,
            memory=PromptMemory(
                current_state="Building the browser director smoke.",
                recent_summary="The stream can already sync word markers to browser actions.",
                long_summary="Use bounded autonomy and switch source on blockers.",
                durable_rules="Never bypass CAPTCHA, login, payment, or social posting flows.",
            ),
        )
        if args.scout_first:
            scout = await planner.scout_next_page(context)
            page = PageSnapshot(
                url=scout.url,
                title=scout.topic,
                visible_text=args.text,
                visible_buttons=("Docs", "Search"),
            )
            context = ScenePlannerContext(
                page=page,
                fallback_url=scout.fallback_url or args.fallback_url,
                chat_summary=f"Scout phase selected {scout.url} for {scout.topic}. Author from the observed page only.",
                memory=context.memory,
            )
        if args.browser_observe:
            observe_url = scout.url if scout is not None else args.url
            screenshot_path = Path(args.screenshot)
            async with BrowserExecutor(
                BrowserExecutorConfig(
                    headless=not args.headed,
                    browser_channel="chrome" if args.headed else None,
                    viewport_width=1280,
                    viewport_height=800,
                    use_native_viewport=False,
                )
            ) as executor:
                await executor.execute(BrowserCue(op="navigate", target=observe_url))
                page = await executor.snapshot()
                await executor.screenshot(screenshot_path)
                observed_screenshot = str(screenshot_path)
            context = ScenePlannerContext(
                page=page,
                fallback_url=(scout.fallback_url if scout is not None else None) or args.fallback_url,
                chat_summary=(
                    f"Browser observe opened {page.url}. Author only from that observed page."
                    if scout is None
                    else f"Scout selected {scout.url}; browser observe opened {page.url}. Author only from that observed page."
                ),
                memory=context.memory,
            )
        result = await planner.plan_next_scene(
            context
        )
    finally:
        await planner.aclose()

    compiled = compile_segment(result.plan)
    print(json.dumps({
        "title": compiled.title,
        "spoken_text": compiled.spoken_text,
        "word_tracking_text": compiled.word_tracking_text,
        "markers": [marker.to_json_record() for marker in compiled.markers],
        "observed_page": {
            "url": page.url,
            "title": page.title,
            "visible_text_chars": len(page.visible_text),
            "viewport_text_chars": len(page.viewport_text),
            "viewport_elements": len(page.viewport_elements),
            "screenshot": observed_screenshot,
        },
        "scout": None if scout is None else {
            "url": scout.url,
            "topic": scout.topic,
            "source_label": scout.source_label,
            "fallback_url": scout.fallback_url,
            "raw_response": scout.raw_response,
        },
        "raw_response": result.raw_response,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
