"""Evaluate the real LLM scene planner against headed/headless browser state.

This harness mirrors the autonomous loop's hot path:

1. snapshot current headed Chrome page,
2. optionally scout the next URL,
3. navigate and observe the real page,
4. capture the same viewport screenshot used in production,
5. call the planner,
6. store raw request/response, parsed scene, validation result, latency, and
   lightweight quality scores.

It does not start HeyGen. This is for prompt/personality/browser-planning
iteration without burning avatar sessions.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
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
from showrunner.cues import BrowserCue, parse_payload
from showrunner.llm_scene_planner import (
    AnthropicSceneClient,
    LLMScenePlanner,
    ScenePlannerContext,
    ScenePlannerError,
    SceneTextClient,
)
from showrunner.memory import PromptMemory
from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, MIN_SEGMENT_SPEECH_SEC, compile_segment


@dataclass(frozen=True)
class EvalScenario:
    key: str
    url: str
    show_goal: str
    fallback_url: str = "https://docs.github.com"


SCENARIOS: dict[str, EvalScenario] = {
    "github_repo": EvalScenario(
        key="github_repo",
        url="https://github.com/microsoft/playwright",
        show_goal=(
            "Run Repo Roast Court on this repository. Explore the README like a live streamer: "
            "scroll, point or highlight specific receipts, praise what is actually good, and leave one useful repair note."
        ),
    ),
    "github_trending": EvalScenario(
        key="github_trending",
        url="https://github.com/trending",
        show_goal=(
            "Run GitHub Trending scouting. Pick something visible and concrete, then make the next scene feel like live discovery, "
            "not a static list readout."
        ),
    ),
    "playwright_docs": EvalScenario(
        key="playwright_docs",
        url="https://playwright.dev/docs/intro",
        show_goal=(
            "Run Docs Interrogation. Inspect whether the quickstart gives real receipts. "
            "The viewer should see the exact install or example evidence before the verdict."
        ),
    ),
    "wikipedia": EvalScenario(
        key="wikipedia",
        url="https://en.wikipedia.org/wiki/Software_testing",
        show_goal=(
            "Run a read-only public-web critique. Use Wikipedia as evidence, scroll/highlight a concrete definition or section, "
            "and keep the host voice sharp but useful."
        ),
    ),
    "arxiv": EvalScenario(
        key="arxiv",
        url="https://arxiv.org/abs/1706.03762",
        show_goal=(
            "Run Paper To Whiteboard mode. Inspect the title and abstract, translate the claim into plain English, "
            "and give one grounded verdict."
        ),
        fallback_url="https://arxiv.org/list/cs.AI/recent",
    ),
}


class TraceSceneClient:
    def __init__(self, inner: SceneTextClient, *, trace_dir: Path, include_image_base64: bool = False):
        self._inner = inner
        self._trace_dir = trace_dir
        self._include_image_base64 = include_image_base64
        self.calls: list[dict[str, Any]] = []
        self._call_index = 0

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        self._call_index += 1
        started = time.perf_counter()
        error: str | None = None
        raw = ""
        try:
            raw = await self._inner.complete(system=system, messages=messages)
            return raw
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            call = {
                "index": self._call_index,
                "latency_ms": latency_ms,
                "system_sha256": hashlib.sha256(system.encode("utf-8")).hexdigest(),
                "system_chars": len(system),
                "message_count": len(messages),
                "has_image": _messages_have_image(messages),
                "messages": _sanitize_messages(messages, include_image_base64=self._include_image_base64),
                "raw_response": raw,
                "error": error,
            }
            self.calls.append(call)
            _write_json(self._trace_dir / f"llm_call_{self._call_index:02d}.json", call)

    async def aclose(self) -> None:
        await self._inner.aclose()


class FakeSceneClient:
    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        del system, messages
        return json.dumps({
            "url": "https://github.com/microsoft/playwright",
            "topic": "fake repo court",
            "source_label": "fake",
            "authored_shots": [
                {
                    "narration": "Let me scroll into the README first, because claims without receipts are just product karaoke on a rented microphone.",
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": "README first",
                },
                {
                    "narration": "Here is the receipt: visible setup steps, a real starting point, and only mild blazer energy. Repair note: add one sharper demo link.",
                    "cue": {"op": "highlight", "target": "Playwright"},
                    "anchor": "receipt",
                },
            ],
        })

    async def aclose(self) -> None:
        return None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-llm", action="store_true", help="Call Anthropic. Default uses a deterministic fake client.")
    parser.add_argument("--scenario", action="append", choices=sorted(SCENARIOS), help="Scenario key. Repeatable. Default: github_repo.")
    parser.add_argument("--turns", type=int, default=1, help="Sequential turns per scenario. With --execute-cues, later turns observe changed page state.")
    parser.add_argument("--no-scout", action="store_true", help="Skip scout_next_page; author directly from the initial URL.")
    parser.add_argument("--no-screenshot", action="store_true", help="Do not send the viewport screenshot to the authoring call.")
    parser.add_argument("--execute-cues", action="store_true", help="Execute planned cues immediately for visual/browser-state QA.")
    parser.add_argument("--headed", action="store_true", help="Show the controlled Chrome window.")
    parser.add_argument("--browser-channel", default="auto", help="'auto' uses Chrome when headed, bundled Chromium otherwise.")
    parser.add_argument("--viewport-width", type=int, default=1280)
    parser.add_argument("--viewport-height", type=int, default=720)
    parser.add_argument("--cursor-speed-scale", type=float, default=1.0)
    parser.add_argument("--scroll-step-px", type=int, default=180)
    parser.add_argument("--scroll-step-delay-ms", type=int, default=45)
    parser.add_argument("--scroll-settle-ms", type=int, default=160)
    parser.add_argument("--out-dir", default="/tmp/showrunner_llm_evals")
    parser.add_argument("--include-image-base64", action="store_true", help="Store exact base64 image blocks in request traces. Usually too noisy.")
    parser.add_argument("--model", default=None, help="Override SHOWRUNNER_LLM_MODEL for this run.")
    parser.add_argument("--temperature", type=float, default=None, help="Override SHOWRUNNER_LLM_TEMPERATURE for this run.")
    return parser


async def _amain() -> int:
    args = _parser().parse_args()
    if args.model:
        os.environ["SHOWRUNNER_LLM_MODEL"] = args.model
    if args.temperature is not None:
        os.environ["SHOWRUNNER_LLM_TEMPERATURE"] = str(args.temperature)

    scenario_keys = args.scenario or ["github_repo"]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.out_dir) / timestamp
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(run_dir / "config.json", {
        "real_llm": args.real_llm,
        "scenarios": scenario_keys,
        "turns": args.turns,
        "scout": not args.no_scout,
        "screenshot": not args.no_screenshot,
        "execute_cues": args.execute_cues,
        "headed": args.headed,
        "viewport": {"width": args.viewport_width, "height": args.viewport_height},
        "model": os.environ.get("SHOWRUNNER_LLM_MODEL", "claude-sonnet-4-6"),
        "temperature": os.environ.get("SHOWRUNNER_LLM_TEMPERATURE", "0.5"),
    })

    browser_channel = _resolve_browser_channel(args.browser_channel, headed=args.headed)
    reports: list[dict[str, Any]] = []
    for key in scenario_keys:
        scenario = SCENARIOS[key]
        scenario_report = await _run_scenario(
            scenario=scenario,
            args=args,
            browser_channel=browser_channel,
            run_dir=run_dir / scenario.key,
        )
        reports.append(scenario_report)

    summary = _summarize_reports(reports)
    _write_json(run_dir / "summary.json", summary)
    print(json.dumps({"run_dir": str(run_dir), "summary": summary}, indent=2))
    return 0 if summary["failed_turns"] == 0 else 1


async def _run_scenario(
    *,
    scenario: EvalScenario,
    args: argparse.Namespace,
    browser_channel: str | None,
    run_dir: Path,
) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    inner_client: SceneTextClient = AnthropicSceneClient.from_env() if args.real_llm else FakeSceneClient()
    traced_client = TraceSceneClient(inner_client, trace_dir=run_dir, include_image_base64=args.include_image_base64)
    planner = LLMScenePlanner(client=traced_client)
    report: dict[str, Any] = {
        "scenario": scenario.key,
        "url": scenario.url,
        "show_goal": scenario.show_goal,
        "turns": [],
    }
    try:
        async with BrowserExecutor(
            BrowserExecutorConfig(
                headless=not args.headed,
                browser_channel=browser_channel,
                viewport_width=args.viewport_width,
                viewport_height=args.viewport_height,
                use_native_viewport=False,
                cursor_speed_scale=args.cursor_speed_scale,
                scroll_step_px=args.scroll_step_px,
                scroll_step_delay_ms=args.scroll_step_delay_ms,
                scroll_settle_ms=args.scroll_settle_ms,
            )
        ) as executor:
            await executor.execute(BrowserCue(op="navigate", target=scenario.url))
            for turn_index in range(max(1, args.turns)):
                turn = await _run_turn(
                    planner=planner,
                    executor=executor,
                    scenario=scenario,
                    args=args,
                    run_dir=run_dir,
                    turn_index=turn_index,
                )
                report["turns"].append(turn)
    finally:
        await planner.aclose()

    report["llm_calls"] = [
        {
            "index": call.get("index"),
            "latency_ms": call.get("latency_ms"),
            "system_chars": call.get("system_chars"),
            "message_count": call.get("message_count"),
            "has_image": call.get("has_image"),
            "error": call.get("error"),
        }
        for call in traced_client.calls
    ]
    _write_json(run_dir / "scenario_report.json", report)
    return report


async def _run_turn(
    *,
    planner: LLMScenePlanner,
    executor: BrowserExecutor,
    scenario: EvalScenario,
    args: argparse.Namespace,
    run_dir: Path,
    turn_index: int,
) -> dict[str, Any]:
    turn_dir = run_dir / f"turn_{turn_index + 1:02d}"
    turn_dir.mkdir(parents=True, exist_ok=True)
    memory = _memory_for_turn(scenario=scenario, turn_index=turn_index)
    page = await executor.snapshot()
    scout_payload: dict[str, Any] | None = None
    scout_hint = ""

    if not args.no_scout:
        scout_context = ScenePlannerContext(
            page=page,
            fallback_url=scenario.fallback_url,
            memory=memory,
            show_goal=scenario.show_goal,
        )
        scout_started = time.perf_counter()
        scout = await planner.scout_next_page(scout_context)
        scout_latency_ms = round((time.perf_counter() - scout_started) * 1000.0, 2)
        scout_payload = {
            "url": scout.url,
            "topic": scout.topic,
            "source_label": scout.source_label,
            "fallback_url": scout.fallback_url,
            "latency_ms": scout_latency_ms,
            "raw_response": scout.raw_response,
        }
        if scout.url.rstrip("/") != page.url.rstrip("/"):
            try:
                await executor.execute(BrowserCue(op="navigate", target=scout.url))
                page = await executor.snapshot()
                scout_hint = f"Scout selected {scout.url}; browser observe opened {page.url}. Author only from that observed page."
            except BrowserActionError as e:
                scout_hint = f"Scout selected {scout.url}, but navigation failed: {e}. Stay on the current observed page."
        else:
            scout_hint = f"Scout chose to stay on {page.url}. Author from the observed page."

    screenshot_path = turn_dir / "viewport.jpg"
    screenshot_bytes: bytes | None = None
    if not args.no_screenshot:
        screenshot_bytes = await executor.screenshot_bytes(full_page=False, jpeg_quality=70)
        screenshot_path.write_bytes(screenshot_bytes)
    else:
        await executor.screenshot(turn_dir / "viewport.png")

    context = ScenePlannerContext(
        page=page,
        fallback_url=scenario.fallback_url,
        memory=memory,
        show_goal=scenario.show_goal,
        chat_summary=scout_hint or "Eval run. Prioritize visible evidence and natural performance beats.",
        page_screenshot=screenshot_bytes,
        screenshot_mime="image/jpeg",
    )

    turn_report: dict[str, Any] = {
        "turn": turn_index + 1,
        "observed_page": _page_summary(page),
        "scout": scout_payload,
        "screenshot": str(screenshot_path),
        "ok": False,
        "error": None,
    }

    started = time.perf_counter()
    try:
        result = await planner.plan_next_scene(context)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        compiled = compile_segment(result.plan)
        cues = [_cue_from_marker(marker) for marker in compiled.markers if marker.type == "CUE"]
        executed = []
        if args.execute_cues:
            for cue_index, cue in enumerate(cues, start=1):
                if cue is None:
                    continue
                try:
                    action = await executor.execute(cue)
                    screenshot = turn_dir / f"after_cue_{cue_index:02d}_{cue.op}.png"
                    await executor.screenshot(screenshot)
                    executed.append({
                        "cue_index": cue_index,
                        "op": cue.op,
                        "target": cue.target,
                        "value": cue.value,
                        "ok": action.ok,
                        "detail": action.detail,
                        "screenshot": str(screenshot),
                    })
                except Exception as e:  # noqa: BLE001 - eval should capture all action failures
                    executed.append({
                        "cue_index": cue_index,
                        "op": cue.op,
                        "target": cue.target,
                        "value": cue.value,
                        "ok": False,
                        "detail": f"{type(e).__name__}: {e}",
                    })
        execution_failures = [item for item in executed if not item.get("ok", False)]
        scores = _score_scene(
            spoken_text=compiled.spoken_text,
            estimated_speech_sec=compiled.estimated_speech_sec,
            cues=[cue for cue in cues if cue is not None],
            page=page,
        )
        scores["executed_cues_ok"] = not execution_failures
        scores["executed_cue_failures"] = execution_failures
        scores["scroll_count"] = sum(1 for cue in cues if cue is not None and cue.op == "scroll")
        scores["page_change_cue_count"] = sum(
            1
            for cue in cues
            if cue is not None and cue.op in {"navigate", "navigate_address_bar", "google_search", "new_tab", "back", "forward", "close_tab", "switch_tab", "click"}
        )
        turn_report.update({
            "ok": not execution_failures,
            "author_latency_ms": latency_ms,
            "error": (
                "executed cue failure: "
                + "; ".join(
                    f"{item.get('op')} {item.get('target') or item.get('value')}: {item.get('detail')}"
                    for item in execution_failures
                )
                if execution_failures
                else None
            ),
            "raw_response": result.raw_response,
            "compiled": {
                "title": compiled.title,
                "spoken_text": compiled.spoken_text,
                "word_tracking_text": compiled.word_tracking_text,
                "estimated_speech_sec": compiled.estimated_speech_sec,
                "word_count": len(compiled.word_tracking_text.split()),
                "markers": [marker.to_json_record() for marker in compiled.markers],
            },
            "scores": scores,
            "executed_cues": executed,
        })
    except (ScenePlannerError, BrowserActionError, Exception) as e:  # noqa: BLE001 - report, don't hide
        turn_report.update({
            "ok": False,
            "author_latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "error": f"{type(e).__name__}: {e}",
        })

    _write_json(turn_dir / "turn_report.json", turn_report)
    return turn_report


def _memory_for_turn(*, scenario: EvalScenario, turn_index: int) -> PromptMemory:
    return PromptMemory(
        current_state=f"LLM eval for {scenario.key}, turn {turn_index + 1}.",
        recent_summary=(
            "Recent show promise: visible browser exploration works best when the host talks about exactly what the audience can see. "
            "Avoid checklist narration; make each action feel like a performance beat."
        ),
        long_summary=(
            "The avatar is a sharp software critic with evidence-first humor. Successful scenes use setup, receipt, joke, and one useful repair note."
        ),
        durable_rules="Never bypass CAPTCHA, login, payment, posting, or private data. Roast artifacts, not people.",
    )


def _score_scene(*, spoken_text: str, estimated_speech_sec: float, cues: list[BrowserCue], page: Any) -> dict[str, Any]:
    lowered = spoken_text.lower()
    initial_viewport_blob = " ".join(
        [
            getattr(page, "title", "") or "",
            getattr(page, "viewport_text", "") or "",
            " ".join(str(item.get("text", "")) for item in getattr(page, "viewport_elements", ()) if isinstance(item, dict)),
        ]
    ).lower()
    page_blob = " ".join([initial_viewport_blob, getattr(page, "visible_text", "") or ""]).lower()
    cue_target_checks = []
    for cue in cues:
        if cue.op in {"scroll", "wait", "back", "forward", "close_tab", "switch_tab"}:
            cue_target_checks.append({"op": cue.op, "target": cue.target or cue.value, "present_in_page": True, "visible_initially": True})
            continue
        target = (cue.target or cue.value or "").strip()
        if not target:
            cue_target_checks.append({"op": cue.op, "target": target, "present_in_page": False, "visible_initially": False})
            continue
        cue_target_checks.append({
            "op": cue.op,
            "target": target,
            "present_in_page": _target_looks_grounded(target, page_blob),
            "visible_initially": _target_looks_grounded(target, initial_viewport_blob),
        })

    visible_terms = _meaningful_terms(initial_viewport_blob)
    spoken_terms = set(_meaningful_terms(lowered))
    overlap = len(spoken_terms.intersection(visible_terms))
    has_repair_note = any(phrase in lowered for phrase in ("repair", "polish note", "fix", "should", "i'd", "i would", "needs", "missing"))
    has_receipt_language = any(phrase in lowered for phrase in ("receipt", "visible", "shows", "claims", "readme", "docs", "evidence"))
    generic_openers = sum(lowered.count(phrase) for phrase in ("let's take a look", "interesting", "in this scene", "first, i will"))
    artifact_roast_not_person = not any(phrase in lowered for phrase in ("this guy", "idiot", "stupid person", "dumb developer"))

    return {
        "duration_ok": MIN_SEGMENT_SPEECH_SEC <= estimated_speech_sec <= MAX_SEGMENT_SPEECH_SEC,
        "cue_count": len(cues),
        "cue_ops": [cue.op for cue in cues],
        "cue_targets_grounded": all(item["present_in_page"] for item in cue_target_checks) if cue_target_checks else True,
        "cue_target_checks": cue_target_checks,
        "visible_term_overlap": overlap,
        "has_repair_note": has_repair_note,
        "has_receipt_language": has_receipt_language,
        "generic_openers": generic_openers,
        "artifact_roast_not_person": artifact_roast_not_person,
        "host_voice_heuristic": (
            artifact_roast_not_person
            and has_receipt_language
            and has_repair_note
            and generic_openers == 0
            and overlap >= 1
        ),
    }


def _meaningful_terms(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.replace("/", " ").replace("-", " ").split():
        term = "".join(ch for ch in raw.lower() if ch.isalnum())
        if len(term) < 5:
            continue
        if term in {"there", "their", "about", "which", "would", "should", "because", "while"}:
            continue
        out.append(term)
    return out[:200]


def _target_looks_grounded(target: str, visible_blob: str) -> bool:
    normalized = " ".join(target.lower().replace("text=", "").replace("css=", "").split())
    if not normalized:
        return False
    if normalized.startswith("#"):
        return True
    if normalized in visible_blob:
        return True
    terms = [term for term in _meaningful_terms(normalized) if term]
    return bool(terms) and any(term in visible_blob for term in terms)


def _cue_from_marker(marker: Any) -> BrowserCue | None:
    payload = getattr(marker, "payload", None)
    if not payload:
        return None
    try:
        return parse_payload(payload)
    except Exception:
        return None


def _page_summary(page: Any) -> dict[str, Any]:
    return {
        "url": page.url,
        "title": page.title,
        "visible_text_chars": len(page.visible_text or ""),
        "viewport_text_chars": len(page.viewport_text or ""),
        "viewport_elements": len(page.viewport_elements or ()),
        "visible_buttons": list(page.visible_buttons or ()),
        "viewport_element_samples": list(page.viewport_elements or ())[:8],
    }


def _sanitize_messages(messages: list[dict[str, Any]], *, include_image_base64: bool) -> list[dict[str, Any]]:
    return [_sanitize_message(message, include_image_base64=include_image_base64) for message in messages]


def _messages_have_image(messages: list[dict[str, Any]]) -> bool:
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        if any(isinstance(block, dict) and block.get("type") == "image" for block in content):
            return True
    return False


def _sanitize_message(message: dict[str, Any], *, include_image_base64: bool) -> dict[str, Any]:
    content = message.get("content")
    if not isinstance(content, list):
        return dict(message)
    blocks = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "image":
            blocks.append(block)
            continue
        source = block.get("source") if isinstance(block.get("source"), dict) else {}
        data = source.get("data") if isinstance(source, dict) else None
        if include_image_base64:
            blocks.append(block)
            continue
        data_text = data if isinstance(data, str) else ""
        blocks.append({
            "type": "image",
            "source": {
                "type": source.get("type"),
                "media_type": source.get("media_type"),
                "data_sha256": hashlib.sha256(data_text.encode("ascii", errors="ignore")).hexdigest() if data_text else None,
                "data_chars": len(data_text),
                "data": "<omitted; pass --include-image-base64 to store exact image block>",
            },
        })
    return {**message, "content": blocks}


def _summarize_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    turns = [turn for report in reports for turn in report.get("turns", [])]
    llm_calls = [call for report in reports for call in report.get("llm_calls", [])]
    ok_turns = [turn for turn in turns if turn.get("ok")]
    failed_turns = [turn for turn in turns if not turn.get("ok")]
    latencies = [float(turn.get("author_latency_ms")) for turn in ok_turns if isinstance(turn.get("author_latency_ms"), (int, float))]
    llm_latencies = [
        float(call.get("latency_ms"))
        for call in llm_calls
        if isinstance(call.get("latency_ms"), (int, float)) and call.get("error") is None
    ]
    vision_latencies = [
        float(call.get("latency_ms"))
        for call in llm_calls
        if isinstance(call.get("latency_ms"), (int, float)) and call.get("has_image") is True and call.get("error") is None
    ]
    durations = [
        float((turn.get("compiled") or {}).get("estimated_speech_sec"))
        for turn in ok_turns
        if isinstance((turn.get("compiled") or {}).get("estimated_speech_sec"), (int, float))
    ]
    host_voice_passes = [
        bool((turn.get("scores") or {}).get("host_voice_heuristic"))
        for turn in ok_turns
    ]
    cue_counts = [
        int((turn.get("scores") or {}).get("cue_count", 0))
        for turn in ok_turns
    ]
    scroll_counts = [
        int((turn.get("scores") or {}).get("scroll_count", 0))
        for turn in ok_turns
    ]
    executed_cues = [
        cue
        for turn in turns
        for cue in turn.get("executed_cues", []) or []
        if isinstance(cue, dict)
    ]
    executed_failures = [cue for cue in executed_cues if not cue.get("ok", False)]
    cue_ops: dict[str, int] = {}
    for turn in ok_turns:
        for op in (turn.get("scores") or {}).get("cue_ops", []) or []:
            if isinstance(op, str):
                cue_ops[op] = cue_ops.get(op, 0) + 1
    return {
        "turns": len(turns),
        "ok_turns": len(ok_turns),
        "failed_turns": len(failed_turns),
        "author_turn_latency_ms": _stats(latencies, bucket=1000.0, mode_key="mode_bucket_ms"),
        "llm_call_latency_ms": _stats(llm_latencies, bucket=1000.0, mode_key="mode_bucket_ms"),
        "vision_author_call_latency_ms": _stats(vision_latencies, bucket=1000.0, mode_key="mode_bucket_ms"),
        "estimated_speech_sec": _stats(durations, bucket=0.5, mode_key="mode_bucket_sec"),
        "host_voice_heuristic_pass_rate": round(sum(host_voice_passes) / len(host_voice_passes), 3) if host_voice_passes else None,
        "cue_count": _stats([float(value) for value in cue_counts], bucket=1.0, mode_key="mode_bucket"),
        "scroll_count": _stats([float(value) for value in scroll_counts], bucket=1.0, mode_key="mode_bucket"),
        "cue_ops": dict(sorted(cue_ops.items())),
        "executed_cues": {
            "count": len(executed_cues),
            "failures": len(executed_failures),
            "success_rate": round((len(executed_cues) - len(executed_failures)) / len(executed_cues), 3) if executed_cues else None,
        },
        "failures": [
            {"turn": turn.get("turn"), "error": turn.get("error")}
            for turn in failed_turns
        ],
    }


def _stats(values: list[float], *, bucket: float, mode_key: str) -> dict[str, float | None]:
    if not values:
        return {"count": 0, "min": None, "mean": None, "max": None, mode_key: None}
    return {
        "count": len(values),
        "min": round(min(values), 2),
        "mean": round(sum(values) / len(values), 2),
        "max": round(max(values), 2),
        mode_key: _mode_bucket(values, bucket=bucket),
    }


def _mode_bucket(values: list[float], *, bucket: float) -> float | None:
    buckets: dict[int, int] = {}
    for value in values:
        bucket_id = int(round(value / bucket))
        buckets[bucket_id] = buckets.get(bucket_id, 0) + 1
    if not buckets:
        return None
    best_bucket, _count = sorted(buckets.items(), key=lambda item: (-item[1], item[0]))[0]
    return round(best_bucket * bucket, 2)


def _resolve_browser_channel(value: str, *, headed: bool) -> str | None:
    normalized = value.strip().lower()
    if normalized in {"", "none", "bundled", "chromium"}:
        return None
    if normalized == "auto":
        return "chrome" if headed else None
    return value.strip()


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
