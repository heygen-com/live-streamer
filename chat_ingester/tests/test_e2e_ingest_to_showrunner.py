"""End-to-end: chat-event-like input → SQLite queue → AutonomousLoop fires ack.

This is the cross-package integration test the design doc called out as
the gap in step 3's per-module testing. It exercises both seams in one
go:

   FakeChatEvent  →  url_filter + dedup + ack_writer + queue_store
                     ──────  chat_ingester  ──────
                                  ▼ SQLite WAL ▼
                     ──────  showrunner  ──────
                     chat_request_queue + autonomous_loop._maybe_dequeue
                                  ▼
                            AutonomousLoop pushes ack scene
                                  ▼
                          assert: producer saw the ack;
                                  SQLite row is 'fired';
                                  shadow preflight navigated.

No Twitch IRC, no Anthropic API, no real browser. The fake-event
source feeds a single dict, the Anthropic client is mocked, and the
showrunner's executor + producer are the existing fakes from
test_autonomous_loop.

This test breaks if either seam regresses — the schema between
ingester writer and showrunner reader, or the autonomous_loop's
chat-preemption integration.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest


# ─── Mount showrunner so we can import it ───────────────────────────
# Both packages live under live-streamer/. chat_ingester imports
# showrunner via sys.path (mirrors how script_producer is loaded by
# the showrunner CLI). Keeps the e2e test in the writer's tests dir
# without forcing showrunner into chat_ingester's pyproject.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "showrunner"))


# Now we can import from both.
from chat_ingester.ack_writer import AckWriter, AckWriterConfig  # noqa: E402
from chat_ingester.dedup import DedupState  # noqa: E402
from chat_ingester.queue_store import EnqueueRequest, QueueStore  # noqa: E402
from chat_ingester.url_filter import extract_github_repo  # noqa: E402

from showrunner.autonomous_loop import (  # noqa: E402
    AutonomousLoop,
    AutonomousLoopConfig,
)
from showrunner.chat_request_queue import ChatRequestQueue  # noqa: E402
from showrunner.commit_queue import CommitQueue  # noqa: E402
from showrunner.event_log import EventLog  # noqa: E402
from showrunner.events import EventType, StreamEvent  # noqa: E402
from showrunner.runtime import ShowrunnerRuntime  # noqa: E402


# ─── Minimal stand-ins for the showrunner test fixtures we need ────


@dataclass
class _FakeContentBlock:
    type: str
    text: str


@dataclass
class _FakeMessagesResponse:
    content: list


class _FakeAnthropic:
    """Returns a fixed ack text — no real Anthropic call."""

    def __init__(self, text: str):
        self.text = text

        class _Messages:
            def __init__(_self, parent: "_FakeAnthropic"):
                _self._parent = parent

            async def create(_self, **kwargs):
                return _FakeMessagesResponse(
                    content=[_FakeContentBlock(type="text", text=_self._parent.text)]
                )

        self.messages = _Messages(self)


class _FakeExecutor:
    """Minimal BrowserExecutor stand-in."""

    def __init__(self, *, url: str = "https://github.com/trending") -> None:
        self._url = url
        self.executed: list = []

    async def snapshot(self):
        from showrunner.browser_director import PageSnapshot
        return PageSnapshot(url=self._url, title="t", visible_text="x", visible_buttons=())

    async def screenshot_bytes(self, *, full_page: bool = False, jpeg_quality: int | None = 70) -> bytes:
        return b"screenshot"

    async def execute(self, cue):
        self.executed.append(cue)
        if cue.op == "navigate" and (cue.target or cue.value):
            self._url = str(cue.target or cue.value)


class _FakeProducer:
    def __init__(self) -> None:
        self.append_calls: list[Any] = []

    async def runway(self):
        return {"runway_sec": 0.0, "queue_depth_sentences": 0, "session_id": "test"}

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
        # Capture the segment so the test can introspect what got pushed.
        self.append_calls.append(segment)
        from showrunner.producer_client import ProducerAppendResult
        return ProducerAppendResult(
            accepted=True, runway_sec=0.0, queue_depth_sentences=1,
            sentences_enqueued=1, session_id="test",
        )


class _ScriptedPlanner:
    """If the chat path works, this should never be called."""

    def __init__(self) -> None:
        self.calls = 0

    async def plan_next_scene(self, context):
        self.calls += 1
        raise RuntimeError("planner.plan_next_scene was called — chat ack didn't preempt")

    async def aclose(self) -> None:
        return None


# ─── Helper: complete browser actions synchronously so the loop ends ─


def _attach_completer(event_log: EventLog):
    async def hook(segment) -> None:
        for marker in segment.compiled.markers:
            event_log.append(
                StreamEvent(
                    type=EventType.BROWSER_ACTION,
                    segment_id=segment.segment_id,
                    payload={"marker_type": marker.type, "ok": True},
                )
            )
    return hook


# ─── The actual end-to-end test ────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_event_through_ingester_into_autonomous_loop(tmp_path: Path) -> None:
    """A single fake chat event → ingester writes row → showrunner
    fires ack → row marked fired."""

    # ───── 1. INGESTER SIDE ─────
    # Simulate a Twitch event: { user, msg_id, text }.
    fake_event = {
        "user": "alice",
        "msg_id": "msg-abc-123",
        "text": "yo this is wild check https://github.com/microsoft/playwright",
    }

    # Run url_filter — extract the GitHub link.
    link = extract_github_repo(fake_event["text"])
    assert link is not None, "url_filter should pick the playwright link"
    assert link.repo_slug == "microsoft/playwright"

    # Run dedup — first submit, should accept.
    dedup = DedupState()
    assert dedup.check_and_record(
        twitch_user=fake_event["user"],
        repo_slug=link.repo_slug,
    ) is None

    # Run ack_writer with mocked Anthropic + precheck disabled (no
    # network) — gets us a deterministic ack text.
    fake_ack_text = "alice dropped microsoft/playwright. Big name, big claim — let's see if the page earns the reputation."
    fake_anthropic = _FakeAnthropic(text=fake_ack_text)
    async with AckWriter(
        config=AckWriterConfig(enable_url_precheck=False),
        anthropic_client=fake_anthropic,
    ) as writer:
        ack = await writer.make_ack(
            twitch_user=fake_event["user"],
            github_url=link.url,
            github_repo=link.repo_slug,
        )
    assert ack.source == "llm"
    assert "playwright" in ack.text.lower()

    # Write to SQLite via queue_store.
    db_path = tmp_path / "chat_queue.sqlite"
    with QueueStore(db_path) as store:
        result = store.enqueue(EnqueueRequest(
            twitch_user=fake_event["user"],
            twitch_msg_id=fake_event["msg_id"],
            github_url=link.url,
            github_repo=link.repo_slug,
            ack_text=ack.text,
            ack_source=ack.source,
        ))
        assert result.accepted is True
        assert store.pending_count() == 1

    # ───── 2. SHOWRUNNER SIDE ─────
    # Open the chat_request_queue against the SAME SQLite file.
    chat_queue = ChatRequestQueue(db_path)
    chat_queue.open()

    # Confirm the showrunner reader sees the row the ingester wrote.
    head = chat_queue.peek_head()
    assert head is not None
    assert head.twitch_user == "alice"
    assert head.github_repo == "microsoft/playwright"
    assert head.github_url == "https://github.com/microsoft/playwright"
    assert head.ack_text == fake_ack_text
    assert head.ack_source == "llm"

    # Spin up an AutonomousLoop wired to that queue.
    event_log = EventLog(tmp_path / "events.sqlite")
    event_log.open()
    main_executor = _FakeExecutor(url="https://github.com/trending")
    preflight_executor = _FakeExecutor(url="https://github.com/trending")
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=producer,
        on_segment_pushed=_attach_completer(event_log),
    )
    planner = _ScriptedPlanner()  # Raises if called — proves preemption.

    loop = AutonomousLoop(
        executor=main_executor,
        preflight_executor=preflight_executor,
        planner=planner,
        runtime=runtime,
        event_log=event_log,
        config=AutonomousLoopConfig(
            max_scenes=1,
            timeout_sec=3.0,
            heygen_push_below_sec=25.0,
            push_poll_interval_sec=0.01,
            actions_wait_timeout_sec=1.0,
            actions_poll_interval_sec=0.01,
            main_tick_interval_sec=0.01,
            memory_compact_every_n_scenes=2,
            max_consecutive_planner_failures=3,
            max_consecutive_browser_failures=3,
            planner_retry_backoff_sec=0.01,
        ),
        chat_queue=chat_queue,
    )
    report = await loop.run()

    # ───── 3. ASSERT THE FULL FLOW WORKED ─────

    # (a) The planner was NEVER called — the chat ack preempted it.
    assert planner.calls == 0

    # (b) The producer received exactly one segment, and it carried
    #     the ack narration (with the user + repo substituted).
    assert len(producer.append_calls) == 1
    pushed = producer.append_calls[0]
    assert "alice" in pushed.compiled.spoken_text.lower()
    assert "playwright" in pushed.compiled.spoken_text.lower()

    # (c) The pushed segment has exactly one DIRECT `navigate` cue targeting
    #     the chat URL (2026-06-01: reverted the google_visit theater — it
    #     tripped google.com/sorry captchas; the repo URL is HEAD-validated so
    #     we navigate straight there, never via a search engine).
    navigate_markers = [
        m for m in pushed.compiled.markers
        if m.payload and '"op": "navigate"' in m.payload
    ]
    assert len(navigate_markers) == 1
    assert not any(
        m.payload and ('"op": "google_visit"' in m.payload or '"op": "google_search"' in m.payload)
        for m in pushed.compiled.markers
    )
    payload = json.loads(navigate_markers[0].payload)
    assert payload["target"] == "https://github.com/microsoft/playwright"

    # (d) Shadow preflight navigated to the chat URL — so the next
    #     iteration's planner snapshot would be of the actual repo.
    nav_cues = [c for c in preflight_executor.executed if c.op == "navigate"]
    assert any(
        c.target == "https://github.com/microsoft/playwright" for c in nav_cues
    ), f"shadow preflight didn't see chat URL; executed: {nav_cues}"

    # (e) SQLite row is marked 'fired' — the ingester won't re-fire
    #     this msg on restart (UNIQUE constraint + status check).
    conn = sqlite3.connect(str(db_path))
    status, ack_source = conn.execute(
        "SELECT status, ack_source FROM chat_requests WHERE twitch_msg_id=?",
        (fake_event["msg_id"],),
    ).fetchone()
    conn.close()
    assert status == "fired"
    assert ack_source == "llm"

    # (f) Show is healthy — stopped because max_scenes=1, not from an alarm.
    assert report.ok is True
    assert report.stop_reason == "max_scenes_reached"

    chat_queue.close()


@pytest.mark.asyncio
async def test_two_chat_events_fire_in_order(tmp_path: Path) -> None:
    """Order-preservation across the seam: two chat events, alice first
    then bob, must fire in that order."""

    db_path = tmp_path / "chat_queue.sqlite"
    with QueueStore(db_path) as store:
        # Alice's row first.
        store.enqueue(EnqueueRequest(
            twitch_user="alice",
            twitch_msg_id="msg-1",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
            ack_text="alice dropped foo/bar. Let's see what shows up.",
            ack_source="template",
        ))
        # Tiny delay so enqueued_at differs.
        await asyncio.sleep(0.02)
        store.enqueue(EnqueueRequest(
            twitch_user="bob",
            twitch_msg_id="msg-2",
            github_url="https://github.com/baz/qux",
            github_repo="baz/qux",
            ack_text="bob suggests baz/qux. Browser is loading.",
            ack_source="template",
        ))

    event_log = EventLog(tmp_path / "events.sqlite")
    event_log.open()
    producer = _FakeProducer()
    chat_queue = ChatRequestQueue(db_path)
    chat_queue.open()

    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(),
        runtime=ShowrunnerRuntime(
            queue=CommitQueue(),
            producer=producer,
            on_segment_pushed=_attach_completer(event_log),
        ),
        event_log=event_log,
        config=AutonomousLoopConfig(
            max_scenes=2, timeout_sec=3.0,
            heygen_push_below_sec=25.0,
            push_poll_interval_sec=0.01,
            actions_wait_timeout_sec=1.0,
            actions_poll_interval_sec=0.01,
            main_tick_interval_sec=0.01,
            planner_retry_backoff_sec=0.01,
        ),
        chat_queue=chat_queue,
    )
    await loop.run()
    chat_queue.close()

    # Two pushes, alice's ack first. The spoken text speaks the HUMANIZED repo
    # name, not the raw slug (the "SPOKEN REPO NAMES" rule drops the owner so
    # "foo/bar" is said as "bar", "baz/qux" as "qux") — assert the natural form.
    assert len(producer.append_calls) == 2
    first_text = producer.append_calls[0].compiled.spoken_text.lower()
    second_text = producer.append_calls[1].compiled.spoken_text.lower()
    assert "alice" in first_text and "bar" in first_text
    assert "bob" in second_text and "qux" in second_text

    # Both rows marked fired.
    conn = sqlite3.connect(str(db_path))
    statuses = conn.execute(
        "SELECT twitch_msg_id, status FROM chat_requests ORDER BY id"
    ).fetchall()
    conn.close()
    assert statuses == [("msg-1", "fired"), ("msg-2", "fired")]


@pytest.mark.asyncio
async def test_duplicate_msg_id_does_not_double_fire(tmp_path: Path) -> None:
    """Ingester restart-safety: writing the same twitch_msg_id twice
    must result in one enqueued row, one fired ack, one push."""
    db_path = tmp_path / "chat_queue.sqlite"
    with QueueStore(db_path) as store:
        req = EnqueueRequest(
            twitch_user="alice",
            twitch_msg_id="msg-replay",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
            ack_text="alice dropped foo/bar. Camera's heading over.",
            ack_source="template",
        )
        first = store.enqueue(req)
        second = store.enqueue(req)  # replay
        assert first.accepted is True
        assert second.accepted is False
        assert second.reason == "duplicate_msg_id"
        assert store.pending_count() == 1

    event_log = EventLog(tmp_path / "events.sqlite")
    event_log.open()
    producer = _FakeProducer()
    chat_queue = ChatRequestQueue(db_path)
    chat_queue.open()

    loop = AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner(),
        runtime=ShowrunnerRuntime(
            queue=CommitQueue(),
            producer=producer,
            on_segment_pushed=_attach_completer(event_log),
        ),
        event_log=event_log,
        config=AutonomousLoopConfig(
            max_scenes=1, timeout_sec=3.0,
            heygen_push_below_sec=25.0,
            push_poll_interval_sec=0.01,
            actions_wait_timeout_sec=1.0,
            actions_poll_interval_sec=0.01,
            main_tick_interval_sec=0.01,
            planner_retry_backoff_sec=0.01,
        ),
        chat_queue=chat_queue,
    )
    await loop.run()
    chat_queue.close()

    # Exactly one push despite two ingester insertion attempts.
    assert len(producer.append_calls) == 1
