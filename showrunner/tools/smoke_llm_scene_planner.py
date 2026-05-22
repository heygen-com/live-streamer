"""Smoke the LLM browser-scene planner.

Default mode uses a deterministic fake model response. Pass --real to call the
Anthropic API using ANTHROPIC_API_KEY and SHOWRUNNER_LLM_MODEL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from showrunner.browser_director import PageSnapshot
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
    try:
        result = await planner.plan_next_scene(
            ScenePlannerContext(
                page=page,
                fallback_url=args.fallback_url,
                memory=PromptMemory(
                    current_state="Building the browser director smoke.",
                    recent_summary="The stream can already sync word markers to browser actions.",
                    long_summary="Use bounded autonomy and switch source on blockers.",
                    durable_rules="Never bypass CAPTCHA, login, payment, or social posting flows.",
                ),
            )
        )
    finally:
        await planner.aclose()

    compiled = compile_segment(result.plan)
    print(json.dumps({
        "title": compiled.title,
        "spoken_text": compiled.spoken_text,
        "markers": [marker.to_json_record() for marker in compiled.markers],
        "raw_response": result.raw_response,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
