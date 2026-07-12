"""Run a full fake-HeyGen vertical slice through real local components.

This exercises:
- ShowrunnerRuntime commit/push policy
- ProducerClient HTTP append
- WordTracker word/SSE parsing and marker scheduling
- /producer/marker_fired -> /activity/segments SSE
- BrowserPipeline + real Playwright BrowserExecutor

It intentionally fakes only HeyGen's upstream word stream.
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

from showrunner.browser_executor import BrowserExecutor, BrowserExecutorConfig
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.commit_queue import CommitQueue, PlannedSegment
from showrunner.event_log import EventLog
from showrunner.events import EventType
from showrunner.memory import compact_memory
from showrunner.producer_client import ProducerClient
from showrunner.runtime import ShowrunnerRuntime
from showrunner.scripted_show import scripted_demo_plans
from showrunner.sse_client import subscribe_segments


SESSION_ID = "fake-session"


@dataclass
class HttpRequest:
    method: str
    path: str
    body: bytes


class FakeOrchestrator:
    def __init__(self) -> None:
        self.appended: dict[str, Any] | None = None
        self.appended_event = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.activity_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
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
                self.appended = json.loads(request.body.decode("utf-8"))
                self.appended_event.set()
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
            elif request.method == "GET" and request.path == "/producer/session_clock":
                await self._session_clock(writer)
            elif request.method == "GET" and request.path == "/producer/words":
                await self._words(writer)
            elif request.method == "POST" and request.path == "/producer/marker_fired":
                event = json.loads(request.body.decode("utf-8"))
                for subscriber in list(self.activity_subscribers):
                    subscriber.put_nowait(event)
                await _response(writer, 202, b"", "text/plain")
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
        await self.appended_event.wait()
        await asyncio.sleep(0.3)
        assert self.appended is not None
        words = _word_entries("old filler words still draining") + _word_entries(self.appended["script"], start_sec=2.0)
        writer.write(f"data: {json.dumps({'words': words})}\n\n".encode("utf-8"))
        await writer.drain()
        await self.stop_event.wait()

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
    screenshot = Path("/tmp/showrunner_full_loop_fake.png")
    event_db = Path("/tmp/showrunner_full_loop_fake.sqlite")
    marker_log = Path("/tmp/showrunner_full_loop_fake_markers.jsonl")
    for path in (event_db, marker_log):
        if path.exists():
            path.unlink()

    fake = FakeOrchestrator()
    base_url = await fake.start()
    event_log = EventLog(event_db)
    event_log.open()
    word_tracker = WordTracker(
        cfg=SimpleNamespace(orchestrator_base_url=base_url, marker_events_log_path=marker_log),
        persistence=None,
    )
    tracker_task = asyncio.create_task(word_tracker.run(), name="word_tracker")

    async with BrowserExecutor(BrowserExecutorConfig(headless=True)) as executor:
        pipeline = BrowserPipeline(executor=executor, event_log=event_log)

        async def browser_consumer() -> None:
            async for event in subscribe_segments(orchestrator_base_url=base_url):
                await pipeline.handle_event(event)
                if len(event_log.by_type(EventType.BROWSER_ACTION, limit=10)) >= 3:
                    return

        browser_task = asyncio.create_task(browser_consumer(), name="browser_pipeline")
        await asyncio.sleep(0.4)

        async def on_segment_pushed(segment: PlannedSegment) -> None:
            await word_tracker.set_active_segment(
                segment_id=segment.segment_id,
                stripped_text=segment.compiled.word_tracking_text,
                markers_json=segment.compiled.markers_json(),
                repo_url=None,
            )

        async with ProducerClient(base_url=base_url) as producer:
            runtime = ShowrunnerRuntime(
                queue=CommitQueue(event_log=event_log),
                producer=producer,
                on_segment_pushed=on_segment_pushed,
            )
            plan = scripted_demo_plans()[0]
            commit = runtime.accept_plan(plan, segment_id="full-loop-seg")
            if not commit.accepted:
                raise RuntimeError(commit.reason)
            runtime_status = await runtime.status()
            push = await runtime.push_next_if_needed()
            if not push.pushed:
                raise RuntimeError(push.reason)

        await asyncio.wait_for(browser_task, timeout=8.0)
        typed = await executor.page.locator("#topic-box").input_value()
        await executor.screenshot(screenshot)

    word_tracker.stop()
    await fake.aclose()
    await asyncio.wait_for(tracker_task, timeout=2.0)

    marker_lines = marker_log.read_text(encoding="utf-8").splitlines()
    actions = event_log.by_type(EventType.BROWSER_ACTION, limit=10)
    memory = compact_memory(event_log, current_state="Completed the fake full-loop vertical slice.")
    event_log.close()
    if typed != "launch timing":
        raise RuntimeError(f"browser type action failed: {typed!r}")
    if len(marker_lines) < 3:
        raise RuntimeError(f"expected at least 3 fired markers, got {len(marker_lines)}")

    print(json.dumps({
        "base_url": base_url,
        "typed": typed,
        "browser_actions": len(actions),
        "marker_events": len(marker_lines),
        "runtime_status": runtime_status.to_payload(),
        "memory_recent": memory.recent_summary,
        "screenshot": str(screenshot),
        "event_log": str(event_db),
        "marker_log": str(marker_log),
    }, indent=2))
    return 0


async def _read_request(reader: asyncio.StreamReader) -> HttpRequest:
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
    return HttpRequest(method=method, path=target.split("?", 1)[0], body=body)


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


def _word_entries(text: str, *, start_sec: float = 1.0) -> list[dict[str, float | str]]:
    tokens = re.findall(r"[A-Za-z0-9']+", text)
    words: list[dict[str, float | str]] = []
    for i, token in enumerate(tokens):
        start = start_sec + i * 0.18
        words.append({"word": token, "start": start, "end": start + 0.12})
    return words


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_amain()))
