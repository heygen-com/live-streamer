"""Integration tests for `_chat_reactor_worker` inside AutonomousLoop.

2026-05-29 v2: rewritten for the unified chat_events stream + bridge-context
prompt. Verifies the worker reads ChatEvent rows, calls the LLM on every
tick that has unconsumed events, passes the bridge context (last spoken +
next queued narration), and inserts a no-cue scene at the FRONT of the
deque when the LLM returns narration.

Gating that USED to exist (debounce/cooldown/min_messages) is gone — the
LLM decides per call whether to react.

These tests build a minimal AutonomousLoop via __new__ + manual attr setup
and stub the chat_event_buffer + episode_client so the worker can be
driven without spawning real LLM calls.
"""

from __future__ import annotations

from collections import deque

import asyncio
import pytest

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig
from showrunner.chat_request_queue import ChatEvent


class _StubEventBuffer:
    """Mimics ChatEventBuffer.flush_pending() + mark_consumed()."""

    def __init__(self, events: list[ChatEvent]) -> None:
        self._events = list(events)
        self.flush_count = 0
        self.consumed_ids: list[int] = []

    def flush_pending(self, *, stale_ttl_sec: int | None = None) -> list[ChatEvent]:
        self.flush_count += 1
        return list(self._events)

    def mark_consumed(self, ids: list[int]) -> None:
        self.consumed_ids.extend(ids)
        consumed = set(ids)
        self._events = [e for e in self._events if e.id not in consumed]


class _StubClient:
    """Mimics SceneTextClient. Returns a canned response or raises."""

    def __init__(self, response: str = '{"narration": "alright, anyway"}') -> None:
        self._response = response
        self.calls: list[dict] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response


def _reactor_loop(
    *,
    event_buffer: _StubEventBuffer | None,
    episode_client: _StubClient | None,
    in_transitions: bool = False,
    tick_sec: float = 5.0,
) -> AutonomousLoop:
    """Build a minimal loop just sufficient to drive the chat reactor.

    The worker iterates on its own asyncio.sleep tick; tests patch
    tick_sec to 0 via `_drive_reactor_for` so iterations are immediate."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    cfg = AutonomousLoopConfig(
        episode_mode=True,
        chat_reactor_enabled=True,
        chat_reactor_tick_sec=tick_sec,
        chat_reactor_max_messages=15,
    )
    loop._config = cfg
    loop._chat_event_buffer = event_buffer
    loop._chat_vibe_buffer = None  # legacy field — unused in v2 worker
    loop._episode_client = episode_client
    loop._stop_event = asyncio.Event()
    loop._episode_in_transitions = in_transitions
    loop._episode_repo_url = "https://github.com/foo/bar"
    loop._episode_scenes = deque()
    loop._show_ledger = None
    loop._recent_spoken_texts = deque(maxlen=6)
    loop._episode_stream_scene_event = asyncio.Event()
    loop._on_debug_event = None
    # Chat-reactor engagement state (2026-06-01): per-episode cap + cooldown +
    # recent-reaction memory for the freshness guard.
    loop._recent_reaction_texts = deque(maxlen=6)
    loop._reactions_this_episode = 0
    loop._reaction_episode_key = ""
    loop._last_reaction_at = None
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _event(
    text: str,
    *,
    id: int = 1,
    user: str = "alice",
    github_repo: str | None = None,
    github_url: str | None = None,
) -> ChatEvent:
    return ChatEvent(
        id=id,
        twitch_user=user,
        text=text,
        enqueued_at="2026-05-29T09:30:00+00:00",
        github_url=github_url,
        github_repo=github_repo,
    )


async def _drive_reactor_for(loop: AutonomousLoop, *, ticks: int) -> None:
    """Run the reactor worker for `ticks` event-loop turns.

    Patches `chat_reactor_tick_sec` to 0 so the worker iterates instantly,
    then yields the event loop enough times for the worker to progress
    through ticks * a few iterations of its inner state."""
    object.__setattr__(loop._config, "chat_reactor_tick_sec", 0.0)
    task = asyncio.create_task(loop._chat_reactor_worker())
    try:
        for _ in range(ticks * 3):
            await asyncio.sleep(0)
    finally:
        loop._stop_event.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


@pytest.mark.asyncio
async def test_reactor_skips_when_buffer_unwired() -> None:
    """No chat_event_buffer → worker sleeps through every tick, never
    fires the LLM."""
    client = _StubClient()
    loop = _reactor_loop(event_buffer=None, episode_client=client)
    await _drive_reactor_for(loop, ticks=5)
    assert client.calls == []
    assert list(loop._episode_scenes) == []


@pytest.mark.asyncio
async def test_reactor_skips_when_no_client_wired() -> None:
    """chat_event_buffer is set but no episode_client → can't author,
    so worker skips silently."""
    buf = _StubEventBuffer([_event("hello")])
    loop = _reactor_loop(event_buffer=buf, episode_client=None)
    await _drive_reactor_for(loop, ticks=5)
    assert list(loop._episode_scenes) == []


@pytest.mark.asyncio
async def test_reactor_skips_when_in_transitions() -> None:
    """While the episode is in transitions (browse/pick), the reactor
    must NOT fire — adding a reaction mid-transition could land cues
    on the wrong page."""
    buf = _StubEventBuffer([_event("hello"), _event("world", id=2)])
    client = _StubClient()
    loop = _reactor_loop(
        event_buffer=buf, episode_client=client, in_transitions=True,
    )
    await _drive_reactor_for(loop, ticks=10)
    assert client.calls == []
    assert list(loop._episode_scenes) == []


@pytest.mark.asyncio
async def test_reactor_skips_when_buffer_empty_no_llm_call() -> None:
    """No new events on this tick → no LLM call. The reactor's only
    optimization: don't burn an LLM call on zero input."""
    buf = _StubEventBuffer([])
    client = _StubClient()
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    await _drive_reactor_for(loop, ticks=5)
    assert client.calls == []


@pytest.mark.asyncio
async def test_reactor_appends_to_imminent_content_scene() -> None:
    """Append-to-next-chunk (2026-06-01): when a normal episode content scene is
    imminent and the combined speech fits the cap, the reply is PREPENDED onto
    that scene's narration (one continuous beat, no extra boundary) — the deque
    stays length 1 and the front scene's text now opens with the reaction."""
    buf = _StubEventBuffer([
        _event("yo this is fire", id=1),
        _event("lets goooo", id=2, user="bob"),
    ])
    client = _StubClient(response='{"narration": "alright chat is hyped, anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)

    from showrunner.segment_plan import SegmentPlan
    existing = SegmentPlan(
        title="claim", narration="The pitch says agentic.", cues=(), source="episode",
    )
    loop._episode_scenes.append(existing)

    await _drive_reactor_for(loop, ticks=5)
    assert len(client.calls) >= 1
    assert len(loop._episode_scenes) == 1                 # prepended, not a new scene
    front = loop._episode_scenes[0]
    assert front.title == "claim" and front.source == "episode"
    assert front.narration.lower().startswith("alright chat is hyped")
    assert "the pitch says agentic" in front.narration.lower()
    assert set(buf.consumed_ids) == {1, 2}


@pytest.mark.asyncio
async def test_reactor_standalone_when_nothing_imminent() -> None:
    """Fallback: with an empty deque (nothing to prepend onto), the reply is
    spliced as a STANDALONE no-cue scene at the front."""
    buf = _StubEventBuffer([_event("yo this is fire", id=1)])
    client = _StubClient(response='{"narration": "alright chat is hyped, anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)

    await _drive_reactor_for(loop, ticks=5)
    assert len(client.calls) >= 1
    assert len(loop._episode_scenes) == 1
    front = loop._episode_scenes[0]
    assert front.title == "chat_react" and front.source == "chat_react"
    assert front.cues == ()
    assert "anyway" in front.narration.lower()
    assert set(buf.consumed_ids) == {1}


@pytest.mark.asyncio
async def test_reactor_consumes_messages_when_llm_returns_none() -> None:
    """Even when the LLM skips ("NONE"), the messages must be consumed
    so the worker doesn't re-process the same dead batch every tick."""
    buf = _StubEventBuffer([_event("generic praise"), _event("lol", id=2)])
    client = _StubClient(response="NONE")
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    await _drive_reactor_for(loop, ticks=5)
    assert set(buf.consumed_ids) == {1, 2}
    assert list(loop._episode_scenes) == []


@pytest.mark.asyncio
async def test_reactor_does_not_consume_when_llm_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the LLM call raises (network blip, quota), messages should
    NOT be consumed — the next cycle gets to try again."""
    buf = _StubEventBuffer([_event("hello"), _event("world", id=2)])

    class _Raising:
        async def complete(self, *, system, messages):
            raise RuntimeError("simulated network failure")

    loop = _reactor_loop(event_buffer=buf, episode_client=_Raising())
    import showrunner.chat_reactor as cr

    async def _raise(*_a, **_kw):
        raise RuntimeError("from worker test")

    monkeypatch.setattr(cr, "author_chat_reaction", _raise)
    await _drive_reactor_for(loop, ticks=3)
    assert buf.consumed_ids == []
    assert list(loop._episode_scenes) == []


@pytest.mark.asyncio
async def test_reactor_passes_bridge_context_to_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The author call must receive the current repo URL + last spoken
    + next queued narration so the LLM can write a bridge reaction."""
    buf = _StubEventBuffer([_event("hi")])
    client = _StubClient(response='{"narration": "ok anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    loop._episode_repo_url = "https://github.com/astral-sh/ruff"
    loop._recent_spoken_texts.appendleft(
        "The install section ships uvx for zero-config bootstrap."
    )
    from showrunner.segment_plan import SegmentPlan
    loop._episode_scenes.append(SegmentPlan(
        title="readme",
        narration="The README admits it's a rewrite of black.",
        cues=(),
        source="episode",
    ))
    captured_kwargs: dict = {}
    real_author = __import__(
        "showrunner.chat_reactor", fromlist=["author_chat_reaction"],
    ).author_chat_reaction

    async def _capturing(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return await real_author(*args, **kwargs)

    import showrunner.chat_reactor as cr
    monkeypatch.setattr(cr, "author_chat_reaction", _capturing)

    await _drive_reactor_for(loop, ticks=5)
    assert captured_kwargs["current_repo_url"] == "https://github.com/astral-sh/ruff"
    assert "uvx" in captured_kwargs["last_spoken_narration"]
    assert "rewrite of black" in captured_kwargs["next_queued_narration"]


@pytest.mark.asyncio
async def test_reactor_url_events_format_with_repo_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """URL drops in chat_events should reach the LLM with a queue-truth
    prefix (`[QUEUED: ...]` if accepted, `[MENTIONED: ...]` otherwise) so the
    model can spot them without re-parsing and can't over-promise a queue
    slot. Here foo/bar is not in any accepted queue → MENTIONED."""
    buf = _StubEventBuffer([
        _event(
            "github.com/foo/bar take a look",
            id=1, user="alice",
            github_url="https://github.com/foo/bar",
            github_repo="foo/bar",
        ),
        _event("nice", id=2, user="bob"),
    ])
    client = _StubClient(response="NONE")
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    captured_kwargs: dict = {}
    real_author = __import__(
        "showrunner.chat_reactor", fromlist=["author_chat_reaction"],
    ).author_chat_reaction

    async def _capturing(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return await real_author(*args, **kwargs)

    import showrunner.chat_reactor as cr
    monkeypatch.setattr(cr, "author_chat_reaction", _capturing)

    await _drive_reactor_for(loop, ticks=5)
    messages = captured_kwargs["messages"]
    # First (URL) message has the queue-truth prefix (MENTIONED — not accepted)
    # and the "already acknowledged at its episode" de-prioritization tag (#2);
    # second (chatter) has @user only.
    assert any("[MENTIONED: foo/bar from @alice — already acknowledged" in m for m in messages)
    assert any(m.startswith("@bob:") and "nice" in m for m in messages)


@pytest.mark.asyncio
async def test_reactor_skips_invalid_narration_build() -> None:
    """If the LLM returns narration that fails to compile_segment (e.g.,
    contains banned control markers), the reactor must skip insertion
    gracefully — no crash, no half-inserted scene. Messages ARE consumed
    (the LLM call succeeded; we just can't use its output)."""
    buf = _StubEventBuffer([_event("hi")])
    client = _StubClient(response='{"narration": "[SEG_START] bad anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    await _drive_reactor_for(loop, ticks=5)
    assert list(loop._episode_scenes) == []
    assert set(buf.consumed_ids) == {1}


# ─── Paste B / reactor engage-more (2026-06-01) ───────────────────────────

@pytest.mark.asyncio
async def test_reactor_respects_per_episode_cap() -> None:
    """At the per-episode cap the worker skips BEFORE the LLM call — bounded
    so it never becomes a reply thread."""
    buf = _StubEventBuffer([_event("great stuff", id=1, user="a")])
    client = _StubClient(response='{"narration": "fresh take, anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    # Already at cap FOR THIS episode (key matches so the per-episode reset
    # doesn't wipe the count).
    loop._reaction_episode_key = loop._episode_repo_url
    loop._reactions_this_episode = loop._config.chat_reactor_max_reactions_per_episode

    await _drive_reactor_for(loop, ticks=3)

    assert client.calls == []  # over cap → no LLM call
    assert not any(getattr(s, "title", "") == "chat_react" for s in loop._episode_scenes)


@pytest.mark.asyncio
async def test_reactor_cap_resets_on_new_episode() -> None:
    """A new episode (repo change) resets the per-episode reaction count."""
    buf = _StubEventBuffer([_event("nice one", id=1, user="a")])
    client = _StubClient(response='{"narration": "sharp eye, that demo is fake, anyway"}')
    loop = _reactor_loop(event_buffer=buf, episode_client=client)
    loop._reactions_this_episode = loop._config.chat_reactor_max_reactions_per_episode
    loop._reaction_episode_key = "https://github.com/old/repo"
    # Current episode is foo/bar (set by the builder) → key mismatch → reset.
    await _drive_reactor_for(loop, ticks=2)
    assert client.calls  # reset allowed the LLM call
    assert loop._reactions_this_episode >= 1
