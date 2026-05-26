"""Drive the multi-scene AutonomousLoop against a fake Module 1.

Three deterministic scenes plan -> commit -> push -> wait-for-browser-actions
back to back. The fake orchestrator keeps `/producer/words` open across all
three pushes and increments cumulative word timestamps so the WordTracker's
prefix gate fires markers correctly per segment.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from script_producer.word_tracker import WordTracker

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig
from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.commit_queue import CommitQueue, PlannedSegment
from showrunner.cues import BrowserCue
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.llm_scene_planner import (
    LLMScenePlanner,
    ScenePlannerContext,
    ScenePlannerResult,
)
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.scripted_show import scripted_demo_plans
from showrunner.segment_plan import SegmentPlan
from showrunner.sse_client import subscribe_segments


SESSION_ID = "fake-multi-session"


@dataclass
class _HttpRequest:
    method: str
    path: str
    body: bytes


class _ScriptedScenePlanner:
    """Returns successive scripted SegmentPlans, one per call."""

    def __init__(self, plans: tuple[SegmentPlan, ...]):
        self._plans = list(plans)
        self._idx = 0

    async def plan_next_scene(self, context: ScenePlannerContext) -> ScenePlannerResult:
        plan = self._plans[self._idx % len(self._plans)]
        self._idx += 1
        # Build the BrowserSceneRequest stub only enough so callers don't crash.
        from showrunner.browser_director import BrowserSceneRequest
        request = BrowserSceneRequest(url=context.page.url, topic=plan.title, snapshot=context.page)
        return ScenePlannerResult(request=request, plan=plan, raw_response="scripted")

    async def aclose(self) -> None:
        return None


class MultiSceneFakeOrchestrator:
    """A multi-segment FakeOrchestrator.

    Differences from the single-scene FakeOrchestrator:
    - /producer/words streams a fresh word batch every time push_segment is
      called, with cumulative timestamps so the WordTracker prefix gate
      advances on each segment.
    - /producer/runway always reports 0.0 so the runtime pushes immediately.
    - /activity/segments subscribers receive every fired marker.
    """

    def __init__(self) -> None:
        self.pushed_segments: list[dict[str, Any]] = []
        self.new_segment_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.activity_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
        self.stop_event = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        assert self._server.sockets is not None
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def aclose(self) -> None:
        self.stop_event.set()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await _read_request(reader)
            if request.method == "GET" and request.path == "/producer/runway":
                await _json(writer, {"runway_sec": 0.0, "queue_depth_sentences": 0, "session_id": SESSION_ID})
            elif request.method == "POST" and request.path == "/producer/direct_mode":
                await _json(writer, {"accepted": True, "external_producer_mode": True, "session_id": SESSION_ID})
            elif request.method == "POST" and request.path == "/producer/push_segment":
                payload = json.loads(request.body.decode("utf-8"))
                self.pushed_segments.append(payload)
                self.new_segment_queue.put_nowait(payload)
                await _json(
                    writer,
                    {
                        "accepted": True,
                        "runway_sec": 0.0,
                        "queue_depth_sentences": 1,
                        "sentences_enqueued": 1,
                        "session_id": SESSION_ID,
                    },
                )
            elif request.method == "POST" and request.path == "/producer/marker_fired":
                event = json.loads(request.body.decode("utf-8"))
                for subscriber in list(self.activity_subscribers):
                    subscriber.put_nowait(event)
                await _response(writer, 202, b"", "text/plain")
            elif request.method == "GET" and request.path == "/producer/session_clock":
                await self._session_clock(writer)
            elif request.method == "GET" and request.path == "/producer/words":
                await self._words(writer)
            elif request.method == "GET" and request.path == "/activity/segments":
                await self._activity_segments(writer)
            else:
                await _response(writer, 404, b"not found", "text/plain")
        except asyncio.IncompleteReadError:
            writer.close()
        except Exception as e:
            await _response(writer, 500, str(e).encode("utf-8"), "text/plain")

    async def _session_clock(self, writer: asyncio.StreamWriter) -> None:
        await _sse_headers(writer)
        payload = {
            "session_id": SESSION_ID,
            "wall_time_at_session_t0_ms": int(time.time() * 1000),
            "sampled_at_wall_ms": int(time.time() * 1000),
            "sample_video_current_time_sec": 0.0,
        }
        writer.write(f"event: clock_anchor\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
        await writer.drain()
        await self.stop_event.wait()

    async def _words(self, writer: asyncio.StreamWriter) -> None:
        await _sse_headers(writer)
        cumulative_start = 1.0
        while not self.stop_event.is_set():
            try:
                segment = await asyncio.wait_for(self.new_segment_queue.get(), timeout=0.25)
            except TimeoutError:
                continue
            words = _word_entries(segment["script"], start_sec=cumulative_start)
            if words:
                cumulative_start = float(words[-1]["end"]) + 0.5
            writer.write(f"data: {json.dumps({'words': words})}\n\n".encode("utf-8"))
            await writer.drain()

    async def _activity_segments(self, writer: asyncio.StreamWriter) -> None:
        await _sse_headers(writer)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.activity_subscribers.append(queue)
        try:
            while not self.stop_event.is_set():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=0.25)
                except TimeoutError:
                    continue
                writer.write(f"event: segment_change\ndata: {json.dumps(event)}\n\n".encode("utf-8"))
                await writer.drain()
        finally:
            self.activity_subscribers.remove(queue)


async def _amain() -> int:
    screenshot = Path("/tmp/showrunner_autonomous_loop_multi.png")
    event_db = Path("/tmp/showrunner_autonomous_loop_multi.sqlite")
    marker_log = Path("/tmp/showrunner_autonomous_loop_multi_markers.jsonl")
    for path in (event_db, marker_log):
        if path.exists():
            path.unlink()

    fake = MultiSceneFakeOrchestrator()
    base_url = await fake.start()
    event_log = EventLog(event_db)
    event_log.open()

    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=base_url, marker_events_log_path=marker_log),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")

    try:
        async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
            await executor.execute(BrowserCue(op="navigate", target=scripted_demo_plans()[0].cues[0].cue.target))

            pipeline = BrowserPipeline(executor=executor, event_log=event_log)

            async def browser_consumer() -> None:
                async for event in subscribe_segments(orchestrator_base_url=base_url):
                    await pipeline.handle_event(event)

            browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")
            await asyncio.sleep(0.3)

            async def on_segment_pushed(segment: PlannedSegment) -> None:
                await word_tracker.set_active_segment(
                    segment_id=segment.segment_id,
                    stripped_text=segment.compiled.word_tracking_text,
                    markers_json=segment.compiled.markers_json(),
                    repo_url=None,
                )

            try:
                async with ProducerClient(base_url=base_url) as producer:
                    runtime = ShowrunnerRuntime(
                        queue=CommitQueue(event_log=event_log),
                        producer=producer,
                        on_segment_pushed=on_segment_pushed,
                    )
                    planner = _ScriptedScenePlanner(scripted_demo_plans())
                    loop = AutonomousLoop(
                        executor=executor,
                        planner=planner,
                        runtime=runtime,
                        event_log=event_log,
                        config=AutonomousLoopConfig(
                            max_scenes=3,
                            timeout_sec=60.0,
                            actions_wait_timeout_sec=20.0,
                            memory_compact_every_n_scenes=2,
                        ),
                    )
                    report = await loop.run()
            finally:
                browser_task.cancel()
                await asyncio.gather(browser_task, return_exceptions=True)

            await executor.screenshot(screenshot)

        word_tracker.stop()
        await fake.aclose()
        await asyncio.wait_for(tracker_task, timeout=2.0)

        marker_lines = marker_log.read_text(encoding="utf-8").splitlines() if marker_log.exists() else []
        actions = event_log.by_type(EventType.BROWSER_ACTION, limit=200)
        memory_compactions = event_log.by_type(EventType.MEMORY_COMPACTED, limit=20)
        segment_completions = event_log.by_type(EventType.SEGMENT_COMPLETED, limit=20)
        event_log.close()

        if report.state.scenes_completed != 3:
            raise RuntimeError(
                f"expected 3 completed scenes, got {report.state.scenes_completed} "
                f"(stop_reason={report.stop_reason})"
            )
        if len(segment_completions) != 3:
            raise RuntimeError(f"expected 3 segment_completed events, got {len(segment_completions)}")
        if len(memory_compactions) < 1:
            raise RuntimeError("expected at least one memory compaction during the loop")

        print(json.dumps({
            "ok": report.ok,
            "stop_reason": report.stop_reason,
            "scenes_completed": report.state.scenes_completed,
            "scenes_failed": report.state.scenes_failed,
            "browser_actions_total": len(actions),
            "marker_events_total": len(marker_lines),
            "memory_compactions": len(memory_compactions),
            "elapsed_sec": report.elapsed_sec,
            "memory_recent": report.memory_recent,
            "event_log": str(event_db),
            "marker_log": str(marker_log),
            "screenshot": str(screenshot),
        }, indent=2))
        return 0 if report.ok else 1
    finally:
        word_tracker.stop()
        await fake.aclose()
        tracker_task.cancel()
        await asyncio.gather(tracker_task, return_exceptions=True)
        event_log.close()


async def _read_request(reader: asyncio.StreamReader) -> _HttpRequest:
    raw = await reader.readuntil(b"\r\n\r\n")
    header_text = raw.decode("iso-8859-1")
    lines = header_text.split("\r\n")
    method, target, _version = lines[0].split(" ", 2)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    body = await reader.readexactly(length) if length else b""
    return _HttpRequest(method=method, path=target.split("?", 1)[0], body=body)


async def _json(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    await _response(writer, 200, json.dumps(payload).encode("utf-8"), "application/json")


async def _response(writer: asyncio.StreamWriter, status: int, body: bytes, content_type: str) -> None:
    reason = {200: "OK", 202: "Accepted", 404: "Not Found", 500: "Internal Server Error"}.get(status, "OK")
    writer.write(
        (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        + body
    )
    await writer.drain()
    writer.close()


async def _sse_headers(writer: asyncio.StreamWriter) -> None:
    writer.write(
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/event-stream\r\n"
        b"Cache-Control: no-cache\r\n"
        b"Connection: keep-alive\r\n\r\n"
    )
    await writer.drain()


def _word_entries(text: str, *, start_sec: float) -> list[dict[str, float | str]]:
    tokens = re.findall(r"[A-Za-z0-9']+", text)
    words: list[dict[str, float | str]] = []
    for i, token in enumerate(tokens):
        start = start_sec + i * 0.14
        words.append({"word": token, "start": start, "end": start + 0.10})
    return words


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
