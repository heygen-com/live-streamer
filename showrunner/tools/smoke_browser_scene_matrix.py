"""Run real browser-scene scenarios and execute the planner's cues.

This is a QA harness for the OBS-visible browser layer. It does not call
HeyGen; it asks the scene planner for a short segment, executes the cue
sidecar in headed/headless Chrome, and saves viewport screenshots after
each action so we can inspect cursor, scroll, click, and highlight polish.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

from showrunner.browser_executor import BrowserActionError, BrowserExecutor, BrowserExecutorConfig
from showrunner.cues import parse_payload
from showrunner.llm_scene_planner import AnthropicSceneClient, LLMScenePlanner, ScenePlannerContext
from showrunner.memory import PromptMemory
from showrunner.segment_plan import compile_segment


@dataclass(frozen=True)
class Scenario:
    key: str
    url: str
    goal: str
    fallback_url: str = "https://docs.github.com"


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        key="github_trending",
        url="https://github.com/trending",
        goal=(
            "Run Repo Roast Court from GitHub Trending. If a visible repo link is safe to inspect, "
            "click or open it, then scroll/highlight evidence from the README. Rate the artifact."
        ),
    ),
    Scenario(
        key="github_repo",
        url="https://github.com/microsoft/playwright",
        goal=(
            "Run Repo Roast Court on this repository. Explore the README with at least one scroll "
            "and one evidence highlight. Praise or roast based only on visible evidence."
        ),
    ),
    Scenario(
        key="github_click_file",
        url="https://github.com/microsoft/playwright",
        goal=(
            "This scenario is specifically testing visible clicking. Run Repo Roast Court, click the "
            "visible CLAUDE.md file link if it is on screen, then stop the scene. The next planner pass "
            "would inspect the opened file. Do not use direct navigate for the file if a visible click works."
        ),
    ),
    Scenario(
        key="docs_quickstart",
        url="https://playwright.dev/docs/intro",
        goal=(
            "Run Docs Interrogation. Inspect whether the quickstart is practical. Scroll or highlight "
            "the exact install or example evidence viewers need to see."
        ),
        fallback_url="https://docs.github.com",
    ),
    Scenario(
        key="wikipedia",
        url="https://en.wikipedia.org/wiki/Software_testing",
        goal=(
            "Run a quick public-web critique segment. Treat Wikipedia as read-only: scroll and highlight "
            "a concrete definition or section, but do not click unless it is obviously useful."
        ),
    ),
    Scenario(
        key="arxiv",
        url="https://arxiv.org/abs/1706.03762",
        goal=(
            "Run Paper To Whiteboard scouting mode. Inspect the arXiv abstract. Scroll or highlight "
            "the abstract/title evidence and give one plain-English verdict."
        ),
        fallback_url="https://arxiv.org/list/cs.AI/recent",
    ),
)


class FakeSceneClient:
    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        del system, messages
        return json.dumps({
            "url": "https://github.com/microsoft/playwright",
            "topic": "fake browser matrix",
            "source_label": "fake",
            "authored_shots": [
                {
                    "narration": "Let me scroll into the README and look for the actual proof.",
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "actual proof",
                },
                {
                    "narration": "There it is: the README title is visible evidence.",
                    "cue": {"op": "highlight", "target": "Playwright"},
                    "anchor": "README title",
                },
            ],
        })

    async def aclose(self) -> None:
        return None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        action="append",
        choices=[scenario.key for scenario in SCENARIOS],
        help="Scenario key to run. Repeat for multiple. Defaults to all scenarios.",
    )
    parser.add_argument("--real-llm", action="store_true", help="Call Anthropic instead of the deterministic fake client")
    parser.add_argument("--headed", action="store_true", help="Show the controlled browser window")
    parser.add_argument("--browser-channel", default="auto", help="'auto' uses Chrome when headed, bundled Chromium otherwise")
    parser.add_argument("--viewport-width", type=int, default=1280)
    parser.add_argument("--viewport-height", type=int, default=800)
    parser.add_argument("--out-dir", default="/tmp/showrunner_scene_matrix")
    parser.add_argument("--pause-ms", type=int, default=450, help="Pause after each cue before taking the screenshot")
    parser.add_argument("--max-actions", type=int, default=5, help="Maximum cues to execute per scenario")
    return parser


def _resolve_browser_channel(value: str, *, headed: bool) -> str | None:
    normalized = value.strip().lower()
    if normalized in {"", "none", "bundled", "chromium"}:
        return None
    if normalized == "auto":
        return "chrome" if headed else None
    return value.strip()


async def _cursor_state(executor: BrowserExecutor) -> dict[str, Any]:
    try:
        return await executor.page.evaluate(
            """
            () => {
              const cursor = document.getElementById('__showrunner_cursor');
              if (!cursor) return {exists: false};
              const rect = cursor.getBoundingClientRect();
              const style = window.getComputedStyle(cursor);
              return {
                exists: true,
                opacity: Number(style.opacity || 0),
                kind: cursor.dataset.kind || 'default',
                x: Math.round(rect.left),
                y: Math.round(rect.top),
                width: Math.round(rect.width),
                height: Math.round(rect.height),
                viewportWidth: window.innerWidth,
                viewportHeight: window.innerHeight,
              };
            }
            """
        )
    except Exception as e:  # noqa: BLE001 - smoke should report, not crash
        return {"exists": False, "error": f"{type(e).__name__}: {e}"}


def _cursor_visible(state: dict[str, Any]) -> bool:
    if not state.get("exists") or float(state.get("opacity") or 0) <= 0:
        return False
    x = float(state.get("x") or -9999)
    y = float(state.get("y") or -9999)
    width = float(state.get("width") or 0)
    height = float(state.get("height") or 0)
    viewport_width = float(state.get("viewportWidth") or 0)
    viewport_height = float(state.get("viewportHeight") or 0)
    return x + width > 0 and y + height > 0 and x < viewport_width and y < viewport_height


async def _viewport_screenshot(executor: BrowserExecutor, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    await executor.page.screenshot(path=str(path), full_page=False)
    return str(path)


async def _run_scenario(
    *,
    scenario: Scenario,
    real_llm: bool,
    headed: bool,
    browser_channel: str | None,
    viewport_width: int,
    viewport_height: int,
    out_dir: Path,
    pause_ms: int,
    max_actions: int,
) -> dict[str, Any]:
    client = AnthropicSceneClient.from_env() if real_llm else FakeSceneClient()
    planner = LLMScenePlanner(client=client)
    report: dict[str, Any] = {"scenario": scenario.key, "url": scenario.url, "actions": []}
    try:
        async with BrowserExecutor(
            BrowserExecutorConfig(
                headless=not headed,
                browser_channel=browser_channel,
                viewport_width=viewport_width,
                viewport_height=viewport_height,
                use_native_viewport=False,
                cursor_speed_scale=0.95,
                scroll_step_px=180,
                scroll_step_delay_ms=45,
                scroll_settle_ms=180,
            )
        ) as executor:
            await executor.execute(parse_payload(json.dumps({"op": "navigate", "target": scenario.url})))
            page = await executor.snapshot()
            screenshot_bytes = await executor.screenshot_bytes(full_page=False, jpeg_quality=70)
            context = ScenePlannerContext(
                page=page,
                fallback_url=scenario.fallback_url,
                show_goal=(
                    scenario.goal
                    + " Prefer 2-4 authored shots. Make the browser visibly explore: scroll, point, "
                    "highlight, or safely click only when the target is public and useful."
                ),
                chat_summary="This is a QA run. Prioritize visible exploration and specific evidence.",
                memory=PromptMemory(
                    current_state=f"QA scenario {scenario.key}",
                    recent_summary="Testing real browser exploration, cursor visibility, scrolling, highlighting, and safe clicks.",
                    long_summary="The streamer should behave like a live software critic, not a static narrator.",
                    durable_rules="Do not log in, post, pay, bypass CAPTCHA, or invent page facts.",
                ),
                page_screenshot=screenshot_bytes,
                screenshot_mime="image/jpeg",
            )
            initial_cursor = await _cursor_state(executor)
            report["initial_page"] = {
                "url": page.url,
                "title": page.title,
                "viewport_elements": len(page.viewport_elements),
            }
            report["initial_cursor"] = initial_cursor
            report["initial_cursor_visible"] = _cursor_visible(initial_cursor)
            report["initial_screenshot"] = await _viewport_screenshot(executor, out_dir / scenario.key / "00-initial.png")
            try:
                result = await planner.plan_next_scene(context)
                compiled = compile_segment(result.plan)
            except Exception as e:  # noqa: BLE001 - matrix should continue per scenario
                report["planning_error"] = f"{type(e).__name__}: {e}"
                report["passed"] = False
                return report
            report.update({
                "title": compiled.title,
                "spoken_text": compiled.spoken_text,
                "markers": [marker.to_json_record() for marker in compiled.markers],
                "raw_response": result.raw_response,
            })

            for index, marker in enumerate(compiled.markers[:max_actions], start=1):
                payload = marker.payload or "{}"
                cue = parse_payload(payload)
                action_record: dict[str, Any] = {
                    "index": index,
                    "char_offset": marker.char_offset,
                    "cue": cue.to_payload(),
                }
                try:
                    action_result = await executor.execute(cue)
                    action_record["ok"] = action_result.ok
                    action_record["detail"] = action_result.detail
                except BrowserActionError as e:
                    action_record["ok"] = False
                    action_record["error"] = str(e)
                await executor.page.wait_for_timeout(max(0, int(pause_ms)))
                cursor = await _cursor_state(executor)
                action_record["cursor"] = cursor
                action_record["cursor_visible"] = _cursor_visible(cursor)
                action_record["screenshot"] = await _viewport_screenshot(
                    executor,
                    out_dir / scenario.key / f"{index:02d}-{cue.op}.png",
                )
                report["actions"].append(action_record)
    finally:
        await planner.aclose()
    if report.get("planning_error"):
        report["passed"] = False
        return report
    report["passed"] = bool(report.get("initial_cursor_visible")) and all(
        action.get("ok") and action.get("cursor_visible") for action in report["actions"]
    )
    return report


async def _amain() -> int:
    args = _parser().parse_args()
    selected = set(args.scenario or [scenario.key for scenario in SCENARIOS])
    scenarios = [scenario for scenario in SCENARIOS if scenario.key in selected]
    out_dir = Path(args.out_dir)
    browser_channel = _resolve_browser_channel(args.browser_channel, headed=args.headed)
    reports = []
    for scenario in scenarios:
        reports.append(
            await _run_scenario(
                scenario=scenario,
                real_llm=args.real_llm,
                headed=args.headed,
                browser_channel=browser_channel,
                viewport_width=args.viewport_width,
                viewport_height=args.viewport_height,
                out_dir=out_dir,
                pause_ms=args.pause_ms,
                max_actions=args.max_actions,
            )
        )

    output = {
        "real_llm": args.real_llm,
        "headed": args.headed,
        "browser_channel": browser_channel or "bundled-chromium",
        "out_dir": str(out_dir),
        "reports": reports,
    }
    print(json.dumps(output, indent=2))
    return 0 if all(report.get("passed") for report in reports) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
