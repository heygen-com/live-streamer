from collections import deque

from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig


def test_episode_config_defaults_off() -> None:
    cfg = AutonomousLoopConfig()
    assert cfg.episode_mode is False
    assert cfg.episode_seed_url == ""


def test_loop_exposes_episode_state_attrs() -> None:
    # The episode-mode attributes exist on a freshly built instance. We use
    # __new__ + minimal attribute setup (no real browser/LLM) to unit-test
    # the episode wiring in isolation.
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url="https://github.com/foo/bar")
    loop._chat_queue = None
    loop._episode_producer = None
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None
    assert loop._config.episode_mode is True
    assert loop._episode_producer is None
    assert list(loop._episode_scenes) == []


# ─── Task 4: episode scene source + _plan_one_scene branch + URL guard ──────

import pytest  # noqa: E402

from showrunner.episode_author import Verdict  # noqa: E402
from showrunner.episode_pipeline import ProducedEpisode  # noqa: E402
from showrunner.segment_plan import SegmentPlan  # noqa: E402


def _episode_loop(producer, *, seed="https://github.com/foo/bar"):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = None  # Plan 5: chat-first selection sees no chat -> seed
    loop._episode_producer = producer
    loop._episode_producer_stream = None  # streaming variant — off for these tests
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None  # Plan 5: chat submitter (None for seed)
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: seed  # live URL matches the episode repo
    # Streaming state (off — no stream task)
    import asyncio as _asyncio
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = _asyncio.Event()
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _seg(title: str) -> SegmentPlan:
    return SegmentPlan(title=title, narration=f"{title} narration long enough to count here.", cues=(), source="episode")


@pytest.mark.asyncio
async def test_next_episode_scene_serves_scenes_in_order_one_producer_call() -> None:
    calls = {"n": 0}

    async def producer(url, *, memory=""):
        calls["n"] += 1
        return ProducedEpisode(segments=[_seg("claim"), _seg("install"), _seg("verdict")],
                               verdict=Verdict(score=30, line="x"), repo_url=url)

    loop = _episode_loop(producer)

    first = await loop._next_episode_scene()
    second = await loop._next_episode_scene()
    third = await loop._next_episode_scene()

    assert [r.plan.title for r in (first, second, third)] == ["claim", "install", "verdict"]
    assert all(r.request.source_label == "episode" for r in (first, second, third))
    assert calls["n"] == 1  # ONE episode compiled for three scenes
    assert loop._episode_verdict.score == 30


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_to_none_when_seed_exhausted() -> None:
    async def producer(url, *, memory=""):
        return ProducedEpisode(segments=[_seg("only")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "only"   # episode scene
    # queue now empty; seed already used -> no url -> None -> reactive fallback
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_returns_empty() -> None:
    async def producer(url, *, memory=""):
        return ProducedEpisode(segments=[], verdict=Verdict(score=0, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # empty grounding -> reactive


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_raises() -> None:
    async def producer(url, *, memory=""):
        raise RuntimeError("capture failed")

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # exception -> reactive


@pytest.mark.asyncio
async def test_url_divergence_clears_queue_and_falls_back() -> None:
    async def producer(url, *, memory=""):
        return ProducedEpisode(segments=[_seg("a"), _seg("b")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "a"  # compiles, serves "a"
    # the visible browser moved off the episode repo before "b"
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    assert await loop._next_episode_scene() is None              # diverged -> drop + fallback
    assert list(loop._episode_scenes) == []                      # queue cleared


@pytest.mark.asyncio
async def test_plan_one_scene_uses_episode_branch_when_available(monkeypatch) -> None:
    loop = _episode_loop(lambda url: None)
    sentinel = object()

    async def fake_next():
        return sentinel

    loop._next_episode_scene = fake_next
    result = await loop._plan_one_scene()
    assert result is sentinel  # episode scene served, reactive path not reached


@pytest.mark.asyncio
async def test_plan_one_scene_falls_through_to_reactive_when_no_episode(monkeypatch) -> None:
    loop = _episode_loop(lambda url: None)

    async def fake_next():
        return None  # no episode scene

    reached = {"reactive": False}

    async def fake_snapshot():
        reached["reactive"] = True
        from showrunner.browser_director import PageSnapshot
        return PageSnapshot(url="https://github.com/foo/bar")

    loop._next_episode_scene = fake_next
    # Minimal reactive-path stubs so _plan_one_scene can proceed past the branch.
    loop._pending_preflight_page = None
    loop._skip_next_scout_once = True   # skip scout to keep the test focused
    loop._latest_memory = None
    loop._executor = type("E", (), {"snapshot": staticmethod(fake_snapshot)})()

    class _Planner:
        async def plan_next_scene(self, ctx):
            return "REACTIVE_RESULT"

    loop._planner = _Planner()
    # vision off to avoid screenshot path
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url="x", vision_enabled=False, two_phase_planning=False)
    loop._show_state = None
    loop._recent_spoken_texts = deque()
    loop._recently_visited = deque()

    result = await loop._plan_one_scene()
    assert reached["reactive"] is True
    assert result == "REACTIVE_RESULT"


# ─── Plan 5: chat-first episode seeding ────────────────────────────────

from showrunner.chat_request_queue import ChatRequest  # noqa: E402


class FakeChatQueue:
    def __init__(self, head: ChatRequest | None = None) -> None:
        self._head = head
        self.fired: list[int] = []
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self) -> ChatRequest | None:
        return self._head

    def mark_fired(self, rid: int) -> None:
        self.fired.append(rid)
        self._head = None

    def mark_skipped(self, rid: int, reason: str) -> None:
        self.skipped.append((rid, reason))
        self._head = None


def _chat_req(*, repo="vercel/next.js", user="alex", source="template", rid=7) -> ChatRequest:
    return ChatRequest(
        id=rid,
        twitch_user=user,
        twitch_msg_id="m1",
        github_url=f"https://github.com/{repo}",
        github_repo=repo,
        ack_text=f"{user} dropped {repo} in chat. Let's see what it claims.",
        ack_source=source,
    )


def _seeding_loop(*, chat_head=None, producer=None, seed=""):
    """Minimal AutonomousLoop with just enough state to drive
    `_select_next_episode_source` / `_compile_next_episode` / `_next_episode_scene`."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = FakeChatQueue(head=chat_head)
    loop._episode_producer = producer
    loop._episode_producer_stream = None  # one-shot path; streaming tests use _streaming_loop
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None
    loop._on_debug_event = None
    # divergence guard reads this; the seeding tests stay on the episode page.
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
    # Streaming state (off — no stream task)
    import asyncio as _asyncio
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = _asyncio.Event()
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _roast(*titles):
    return [
        SegmentPlan(
            title=t, narration=f"{t} narration long enough to count here.",
            cues=(), source="episode",
        )
        for t in titles
    ]


@pytest.mark.asyncio
async def test_chat_repo_becomes_episode_with_ack_first_and_submitter() -> None:
    """A pending chat repo becomes a full episode: ack scene first
    (names submitter, navigates to the repo), then the roast scenes.
    `mark_fired` is called once; submitter + verdict are threaded for Plan 7."""
    produced_for: dict[str, str] = {}

    async def producer(url, *, memory=""):
        produced_for["url"] = url
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(score=28, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)

    first = await loop._next_episode_scene()   # compiles
    # FIRST scene is the chat-ack: names submitter + navigates.
    assert first is not None
    assert first.plan.source == "chat_ack"
    assert any(c.cue.op == "navigate" for c in first.plan.cues)
    assert "alex" in first.plan.narration
    # The producer captured the chat repo, not the seed.
    assert produced_for["url"] == "https://github.com/vercel/next.js"
    # Submitter + verdict threaded for Plan 7.
    assert loop._episode_submitter == "alex"
    assert loop._episode_verdict is not None
    assert loop._episode_verdict.score == 28
    # Then the roast scenes in order.
    s2 = await loop._next_episode_scene()
    s3 = await loop._next_episode_scene()
    assert s2 is not None and s2.plan.title == "claim"
    assert s3 is not None and s3.plan.title == "verdict"
    # Chat row marked fired exactly once.
    assert loop._chat_queue.fired == [7]
    assert loop._chat_queue.skipped == []


@pytest.mark.asyncio
async def test_bad_chat_url_queues_apology_and_marks_skipped() -> None:
    """template_bad_url: apology scene only (no navigate, no production),
    `mark_skipped` called, producer never invoked."""
    async def producer(url, *, memory=""):  # pragma: no cover - must not run
        raise AssertionError("producer must not run for a bad url")

    loop = _seeding_loop(chat_head=_chat_req(source="template_bad_url"), producer=producer)
    scene = await loop._next_episode_scene()

    assert scene is not None
    # Apology came out — source label was the ack scene's source.
    assert scene.plan.source in ("template_bad_url", "chat_ack")
    # No navigate cue (the repo is dead).
    assert all(c.cue.op != "navigate" for c in scene.plan.cues)
    # mark_skipped fired with id 7, mark_fired did NOT.
    assert loop._chat_queue.skipped and loop._chat_queue.skipped[0][0] == 7
    assert loop._chat_queue.fired == []
    # Submitter not threaded (the apology isn't a roast); verdict is None.
    assert loop._episode_verdict is None


@pytest.mark.asyncio
async def test_empty_chat_queue_falls_back_to_reactive() -> None:
    """No chat head + no seed ⇒ no episode source ⇒ None (reactive)."""
    async def producer(url, *, memory=""):  # pragma: no cover - must not run
        raise AssertionError("no chat, no seed -> no production")

    loop = _seeding_loop(chat_head=None, producer=producer, seed="")
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_seed_used_when_chat_empty() -> None:
    """No chat head but a seed URL ⇒ produce the seed episode (no ack scene)."""
    async def producer(url, *, memory=""):
        assert url == "https://github.com/seed/repo"
        return ProducedEpisode(
            segments=_roast("claim"),
            verdict=Verdict(score=15, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(chat_head=None, producer=producer, seed="https://github.com/seed/repo")
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.title == "claim"           # seed episode, no ack first
    assert loop._episode_submitter is None        # not a chat episode
    assert loop._chat_queue.fired == []           # no chat row touched


@pytest.mark.asyncio
async def test_planner_worker_skips_reactive_chat_dequeue_in_episode_mode() -> None:
    """In episode mode the reactive `_maybe_dequeue_chat_request` path is OFF
    (the episode seeding owns chat). In reactive mode it stays ON."""
    loop = _seeding_loop(chat_head=_chat_req(), producer=None)
    assert loop._reactive_chat_enabled() is False
    loop._config = AutonomousLoopConfig(episode_mode=False)
    assert loop._reactive_chat_enabled() is True


@pytest.mark.asyncio
async def test_chat_repo_used_even_when_seed_is_set() -> None:
    """Chat queue WINS over the configured seed — that's the whole point."""
    async def producer(url, *, memory=""):
        return ProducedEpisode(
            segments=_roast("verdict"),
            verdict=Verdict(score=20, line="x"),
            repo_url=url,
        )

    loop = _seeding_loop(
        chat_head=_chat_req(repo="some/chat-repo"),
        producer=producer,
        seed="https://github.com/seed/notused",
    )
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.source == "chat_ack"   # ack first, not the seed
    # episode_repo_url is the chat repo (NOT the seed).
    assert loop._episode_repo_url == "https://github.com/some/chat-repo"
    # The seed wasn't consumed.
    assert loop._episode_seeded is False


@pytest.mark.asyncio
async def test_chat_repo_produce_failure_falls_back_to_reactive_after_ack() -> None:
    """When the producer raises on a good chat URL, the ack still
    fires (mark_fired records that we acked) but no roast scenes are queued.
    Subsequent calls return None ⇒ reactive."""
    async def producer(url, *, memory=""):
        raise RuntimeError("capture failed")

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)
    first = await loop._next_episode_scene()
    # producer failed -> episode_empty path -> NO ack queued either.
    # (We don't want a bare ack with no roast; reactive picks back up.)
    assert first is None
    # mark_fired was NOT called (no scenes queued => no firing recorded).
    assert loop._chat_queue.fired == []
    assert loop._chat_queue.skipped == []


# ─── Streaming variant ──────────────────────────────────────────────────

import asyncio  # noqa: E402


def _streaming_loop(*, chat_head=None, producer_stream=None, seed=""):
    """Minimal AutonomousLoop with the streaming-producer wiring set up.

    Mirrors `_seeding_loop` but adds the streaming state and binds
    `episode_producer_stream` so `_compile_next_episode` routes to the
    streaming path."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._config = AutonomousLoopConfig(episode_mode=True, episode_seed_url=seed)
    loop._chat_queue = FakeChatQueue(head=chat_head)
    loop._episode_producer = None  # streaming-only loop
    loop._episode_producer_stream = producer_stream
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
    # Streaming state.
    loop._episode_stream_task = None
    loop._episode_stream_complete = True
    loop._episode_stream_scene_event = asyncio.Event()
    # Sub-second timeouts so the stall + first-scene-timeout tests don't
    # actually wait 12s / 60s of wall time.
    loop._episode_stream_scene_wait_sec = 0.2
    loop._episode_stream_first_scene_wait_sec = 1.0
    # Plan 6: fresh ledger per test so prior-test state doesn't leak in
    from showrunner.show_ledger import ShowLedger as _ShowLedger
    loop._show_ledger = _ShowLedger()
    # _clock is read by the streaming timing telemetry — use monotonic so
    # elapsed timings in test log output match wall time.
    import time as _time
    loop._clock = _time.monotonic
    return loop


def _stream_scene(title: str) -> SegmentPlan:
    return SegmentPlan(
        title=title, narration=f"{title} narration long enough to count here.",
        cues=(), source="episode",
    )


@pytest.mark.asyncio
async def test_streaming_chat_episode_serves_ack_first_then_streamed_scenes() -> None:
    """Streaming path with chat-ack: the ack is queued IMMEDIATELY (the avatar
    greets the submitter while the LLM authors), then scenes arrive in order,
    then the verdict closes the stream."""
    yielded: list[str] = []

    def producer_stream(url, *, memory=""):
        async def _agen():
            yielded.append(f"open:{url}")
            for title in ("claim", "install", "verdict"):
                yielded.append(f"scene:{title}")
                yield _stream_scene(title)
            yield Verdict(score=42, line="Mid.")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    # First call: triggers compile_streaming. The chat-ack is appended sync,
    # then a background task spins up to stream roast scenes.
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.source == "chat_ack"   # the nav/ack scene came first
    assert any(c.cue.op == "navigate" for c in first.plan.cues)

    # Wait for the stream task to finish so subsequent pops drain the deque
    # deterministically (in production, the pusher's 20s gate provides this
    # slack naturally).
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    # Subsequent scenes are the roast, in order.
    titles = []
    for _ in range(3):
        ev = await loop._next_episode_scene()
        if ev is None:
            break
        titles.append(ev.plan.title)
    assert titles == ["claim", "install", "verdict"]

    # The verdict was captured from the stream.
    assert loop._episode_verdict is not None
    assert loop._episode_verdict.score == 42
    # The chat row was marked fired exactly once (on first scene arrival).
    assert loop._chat_queue.fired == [7]
    # Stream eventually completed.
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_streaming_seed_episode_waits_for_first_scene_before_returning() -> None:
    """Without a chat-ack the deque is empty at compile time. The streaming
    compile must block until the first scene arrives (otherwise the caller
    sees an empty deque and falls back to reactive immediately, wasting the
    work the LLM is doing in the background)."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            yield Verdict(score=5, line="Boilerplate.")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    first = await loop._next_episode_scene()
    assert first is not None
    assert first.plan.title == "claim"
    assert loop._episode_repo_url == "https://github.com/foo/bar"
    assert loop._episode_submitter is None  # seed has no submitter


@pytest.mark.asyncio
async def test_streaming_url_divergence_cancels_stream_and_clears_queue() -> None:
    """If the visible browser moves off the episode repo, the streaming task
    is cancelled and the deque is cleared — we don't want scenes for a page
    we're no longer on to keep arriving in the background."""
    started = asyncio.Event()
    cancelled = {"n": 0}

    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            started.set()
            try:
                # Block — simulate the LLM authoring scene 2 slowly.
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled["n"] += 1
                raise
            yield _stream_scene("install")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    first = await loop._next_episode_scene()  # ack
    assert first is not None
    # Wait for the stream to actually emit scene 1 so we know it's running.
    await loop._next_episode_scene()  # scene 1
    await started.wait()

    # The user / a stale reactive scene moved the visible browser away.
    loop._safe_visible_url = lambda: "https://github.com/other/elsewhere"
    result = await loop._next_episode_scene()
    assert result is None
    assert list(loop._episode_scenes) == []
    # Wait for cancellation propagation.
    if loop._episode_stream_task is not None:
        try:
            await loop._episode_stream_task
        except (asyncio.CancelledError, Exception):
            pass
    assert cancelled["n"] == 1


@pytest.mark.asyncio
async def test_streaming_empty_stream_does_not_mark_fired() -> None:
    """If the producer yields no scenes (e.g., capture succeeded but the LLM
    response failed to parse), `mark_fired` MUST NOT be called — the chat row
    stays pending for the next iteration."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            return
            yield  # pragma: no cover - unreachable
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    result = await loop._next_episode_scene()
    # The ack scene was appended sync before the stream started; it gets
    # served. But the stream produced nothing — so mark_fired never fires.
    # (Match the one-shot path's "empty roast → no mark_fired" lifecycle.)
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    assert loop._chat_queue.fired == []
    # The ack still served (the avatar said something useful).
    assert result is not None
    assert result.plan.source == "chat_ack"


@pytest.mark.asyncio
async def test_streaming_compile_is_skipped_while_a_stream_is_already_in_flight() -> None:
    """A second `_compile_next_episode` while a stream is still running must
    be a no-op — otherwise we'd open two concurrent author calls and two
    deque-feeding tasks for the same episode."""
    starts = {"n": 0}
    proceed = asyncio.Event()

    def producer_stream(url, *, memory=""):
        starts["n"] += 1
        async def _agen():
            yield _stream_scene("claim")
            await proceed.wait()  # hold the stream open
            yield Verdict(score=1, line="x")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    await loop._next_episode_scene()  # ack
    await loop._next_episode_scene()  # scene 1 — stream is now in flight
    assert starts["n"] == 1

    # Force a second compile attempt directly (the loop's normal path goes
    # through `_next_episode_scene`'s wait-for-scene-event, which would NOT
    # call compile again because the stream is active — but a defensive
    # compile must also be a no-op).
    await loop._compile_next_episode()
    assert starts["n"] == 1  # no second stream started

    proceed.set()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task


@pytest.mark.asyncio
async def test_streaming_cancellation_propagates_into_producer_generator() -> None:
    """Stream-task cancellation MUST raise CancelledError inside the
    producer's async generator — that's what triggers the underlying
    Anthropic `messages.stream` context manager's `__aexit__` and closes
    the SSE connection. Without this, we'd leak a long-lived HTTP stream
    every time URL divergence cancels an episode."""
    cancelled_inside_generator = asyncio.Event()

    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("first")
            try:
                # Block — simulate the LLM mid-authoring scene 2.
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled_inside_generator.set()
                raise
            yield _stream_scene("never")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    first = await loop._next_episode_scene()
    assert first is not None and first.plan.title == "first"

    # Force divergence — should cancel the stream task.
    loop._safe_visible_url = lambda: "https://github.com/other/place"
    await loop._next_episode_scene()  # detects divergence, cancels

    # Give the cancellation a moment to propagate through the generator.
    if loop._episode_stream_task is not None:
        try:
            await asyncio.wait_for(loop._episode_stream_task, timeout=1.0)
        except (asyncio.CancelledError, Exception):
            pass

    assert cancelled_inside_generator.is_set(), (
        "CancelledError did NOT reach the producer's async generator. "
        "Without this propagation, the Anthropic messages.stream HTTP "
        "connection would leak on URL divergence."
    )


@pytest.mark.asyncio
async def test_next_episode_scene_returns_none_when_stream_stalls_between_scenes() -> None:
    """When the producer stalls (no scene for `_episode_stream_scene_wait_sec`),
    `_next_episode_scene` returns None so the loop can fall back to reactive
    instead of hanging the show. The stream task stays alive in the
    background — the next call picks up whatever it produced later."""
    started = asyncio.Event()
    unblock = asyncio.Event()

    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("first")
            started.set()
            await unblock.wait()  # stall until the test releases us
            yield _stream_scene("second")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    # The helper sets scene_wait_sec=0.2 so this test is sub-second.
    first = await loop._next_episode_scene()
    assert first is not None and first.plan.title == "first"
    await started.wait()

    # Stream is stalled. The wait should time out and return None.
    t0 = asyncio.get_event_loop().time()
    result = await loop._next_episode_scene()
    elapsed = asyncio.get_event_loop().time() - t0
    assert result is None
    # The wait should have lasted approximately scene_wait_sec, not 12s.
    assert 0.15 <= elapsed <= 1.0, f"stall wait took {elapsed:.2f}s — should be ~0.2s"

    # Stream task still running — let it finish.
    unblock.set()
    if loop._episode_stream_task is not None:
        try:
            await asyncio.wait_for(loop._episode_stream_task, timeout=1.0)
        except (asyncio.CancelledError, Exception):
            pass


@pytest.mark.asyncio
async def test_streaming_seed_first_scene_timeout_clears_episode_state() -> None:
    """For a seed episode (no nav_plan), `_compile_next_episode_streaming`
    waits for the first scene. If that wait times out (stream never produces
    anything), the task is cancelled AND `_episode_repo_url` is cleared
    so subsequent compiles can try again."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            # Stall longer than the first-scene-wait timeout (1.0s in tests).
            await asyncio.sleep(10)
            yield _stream_scene("never")  # pragma: no cover
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")

    t0 = asyncio.get_event_loop().time()
    result = await loop._next_episode_scene()
    elapsed = asyncio.get_event_loop().time() - t0
    assert result is None
    # Should have timed out around first_scene_wait_sec (1.0s), not 60s.
    assert 0.9 <= elapsed <= 2.5, f"first-scene wait took {elapsed:.2f}s — should be ~1.0s"
    # State cleared so the next compile attempt isn't gated on the stale URL.
    assert loop._episode_repo_url == ""
    assert loop._episode_stream_complete is True


@pytest.mark.asyncio
async def test_streaming_chat_episode_marks_fired_exactly_once_across_multiple_scenes() -> None:
    """mark_fired fires inside the stream task's first-scene branch (gated
    by an asyncio.Event check). Subsequent scenes MUST NOT re-trigger it —
    otherwise the chat row gets re-marked on every scene, polluting the
    queue's lifecycle logs."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("install")
            yield _stream_scene("verdict")
            yield Verdict(score=42, line="x")
        return _agen()

    loop = _streaming_loop(chat_head=_chat_req(), producer_stream=producer_stream)
    await loop._next_episode_scene()  # ack
    # Let the stream task drain.
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    # Pop the rest sequentially — mark_fired ALREADY happened on first scene
    # arrival inside the stream task, BEFORE these pops.
    for _ in range(3):
        await loop._next_episode_scene()

    assert loop._chat_queue.fired == [7], (
        f"mark_fired was called {len(loop._chat_queue.fired)} times — must be exactly 1"
    )


@pytest.mark.asyncio
async def test_streaming_logs_time_to_first_scene_metric(caplog) -> None:
    """The streaming path's reason to exist is "scene 1 ready faster." The
    `episode_stream_first_scene` log must fire with a measured
    `first_scene_sec`, and `episode_stream_done` must close with both
    `first_scene_sec` AND `total_elapsed_sec`. Regression test: if anyone
    refactors away the timing instrumentation, this catches it before live."""
    import logging

    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("verdict")
            yield Verdict(score=20, line="x")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream, seed="https://github.com/foo/bar")
    with caplog.at_level(logging.INFO, logger="showrunner.autonomous_loop"):
        await loop._next_episode_scene()
        # Drain
        if loop._episode_stream_task is not None:
            await loop._episode_stream_task

    msgs = " | ".join(r.getMessage() for r in caplog.records)
    # Stream open event fires before any scene
    assert "episode_stream_opened" in msgs
    # First-scene timing event fires once
    assert "episode_stream_first_scene " in msgs and "first_scene_sec=" in msgs
    # Per-scene-arrival fires per scene (2 roast scenes)
    arrival_count = sum(1 for r in caplog.records if "episode_stream_scene_arrived" in r.getMessage())
    assert arrival_count == 2, f"expected 2 scene_arrived logs, got {arrival_count}"
    # Verdict-arrived event fires
    assert "episode_stream_verdict_arrived" in msgs
    # Stream done event includes both timing fields
    done_msgs = [r.getMessage() for r in caplog.records if "episode_stream_done" in r.getMessage()]
    assert len(done_msgs) == 1
    assert "first_scene_sec=" in done_msgs[0]
    assert "total_elapsed_sec=" in done_msgs[0]


# ─── Plan 6: cross-episode memory (ShowLedger) ─────────────────────────


class _MultiHeadChatQueue:
    """A chat queue that yields a SEQUENCE of heads (one per peek_head),
    popping on mark_fired. Used to drive multi-episode tests where each
    episode pulls a different chat repo."""

    def __init__(self, heads: list[ChatRequest]) -> None:
        self._heads = list(heads)
        self.fired: list[int] = []
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self) -> ChatRequest | None:
        return self._heads[0] if self._heads else None

    def mark_fired(self, rid: int) -> None:
        self.fired.append(rid)
        if self._heads:
            self._heads.pop(0)

    def mark_skipped(self, rid: int, reason: str) -> None:
        self.skipped.append((rid, reason))
        if self._heads:
            self._heads.pop(0)


@pytest.mark.asyncio
async def test_memory_threads_into_producer_and_summary_recorded_oneshot() -> None:
    """Plan 6: across TWO chat episodes, the second producer call's
    `memory=` includes a rendered summary of the first episode."""
    seen_memory: list[str] = []

    async def producer(url, *, memory=""):
        seen_memory.append(memory)
        title = "react" if "react" in url else "vue"
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(
                score=(72 if title == "react" else 31),
                line=f"{title} verdict.",
            ),
            repo_url=url,
        )

    loop = _seeding_loop(producer=producer)
    loop._chat_queue = _MultiHeadChatQueue([
        _chat_req(repo="facebook/react", user="kev", rid=1),
        _chat_req(repo="vuejs/vue", user="sam", rid=2),
    ])

    # Episode 1 (react): drain its 3 scenes (ack + claim + verdict).
    for _ in range(3):
        await loop._next_episode_scene()
    # Episode 2 (vue): first call triggers compile #2.
    await loop._next_episode_scene()

    # Episode 1 saw EMPTY memory; episode 2's memory mentions react + score.
    assert seen_memory[0] == ""
    assert "facebook/react" in seen_memory[1]
    assert "72" in seen_memory[1]
    assert "kev" in seen_memory[1]  # submitter threaded into rendered memory
    assert loop._chat_queue.fired == [1, 2]


@pytest.mark.asyncio
async def test_ledger_records_repo_score_and_submitter_oneshot() -> None:
    """Plan 6: a single chat episode records an EpisodeSummary with the
    repo slug, verdict score, verdict line, beats, and submitter."""
    async def producer(url, *, memory=""):
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(score=44, line="Mid."),
            repo_url=url,
        )

    loop = _seeding_loop(
        chat_head=_chat_req(repo="foo/bar", user="alex", rid=9),
        producer=producer,
    )
    await loop._next_episode_scene()  # compiles episode 1

    recent = loop._show_ledger.recent(5)
    assert len(recent) == 1
    s = recent[0]
    assert s.repo == "foo/bar"
    assert s.score == 44
    assert s.verdict_line == "Mid."
    assert s.submitter == "alex"
    assert "claim" in s.beats and "verdict" in s.beats


@pytest.mark.asyncio
async def test_ledger_skips_record_on_empty_producer_oneshot() -> None:
    """If the producer returns no scenes, the loop should NOT record an
    EpisodeSummary (nothing meaningful happened)."""
    async def producer(url, *, memory=""):
        return ProducedEpisode(
            segments=[], verdict=Verdict(score=0, line="x"), repo_url=url,
        )

    loop = _seeding_loop(chat_head=_chat_req(rid=1), producer=producer)
    await loop._next_episode_scene()

    assert loop._show_ledger.recent(5) == []


# ─── Plan 6: same memory wiring on the STREAMING path ──────────────────


@pytest.mark.asyncio
async def test_streaming_memory_threads_into_producer_and_summary_recorded() -> None:
    """Plan 6 streaming: across two chat-driven streaming episodes, the
    second producer's `memory=` includes a rendered summary of the first."""
    seen_memory: list[str] = []

    def producer_stream(url, *, memory=""):
        seen_memory.append(memory)
        title = "react" if "react" in url else "vue"
        score = 72 if title == "react" else 31

        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("verdict")
            yield Verdict(score=score, line=f"{title} verdict.")
        return _agen()

    loop = _streaming_loop(producer_stream=producer_stream)
    loop._chat_queue = _MultiHeadChatQueue([
        _chat_req(repo="facebook/react", user="kev", rid=1),
        _chat_req(repo="vuejs/vue", user="sam", rid=2),
    ])

    # Episode 1: drain ack + 2 roast scenes, then wait for stream to finish.
    await loop._next_episode_scene()  # ack — triggers compile #1
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    while loop._episode_scenes:
        await loop._next_episode_scene()

    # Episode 2: pop next scene — triggers compile #2 with memory from #1.
    await loop._next_episode_scene()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    # First producer call saw empty memory; second saw react summary.
    assert seen_memory[0] == ""
    assert len(seen_memory) >= 2
    assert "facebook/react" in seen_memory[1]
    assert "72" in seen_memory[1]
    assert "kev" in seen_memory[1]


@pytest.mark.asyncio
async def test_streaming_ledger_records_after_stream_completes() -> None:
    """Plan 6 streaming: after the stream finishes (Verdict yielded), the
    ledger has one EpisodeSummary with the right repo/score/beats/submitter."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            yield _stream_scene("install")
            yield _stream_scene("verdict")
            yield Verdict(score=22, line="Buried install command.")
        return _agen()

    loop = _streaming_loop(
        chat_head=_chat_req(repo="alice/dotfiles", user="bob", rid=4),
        producer_stream=producer_stream,
    )
    await loop._next_episode_scene()  # ack — triggers compile
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    recent = loop._show_ledger.recent(5)
    assert len(recent) == 1
    s = recent[0]
    assert s.repo == "alice/dotfiles"
    assert s.score == 22
    assert s.verdict_line == "Buried install command."
    assert s.submitter == "bob"
    # All three streamed scene titles are in the beats list, in order.
    assert s.beats == ("claim", "install", "verdict")


@pytest.mark.asyncio
async def test_streaming_ledger_does_not_record_when_no_verdict() -> None:
    """Plan 6 streaming: a stream that fails before yielding a Verdict
    should NOT record a summary (an incomplete episode would mislead the
    next LLM call about what was actually covered)."""
    def producer_stream(url, *, memory=""):
        async def _agen():
            yield _stream_scene("claim")
            # No Verdict — simulate stream cut off before reaching the end.
        return _agen()

    loop = _streaming_loop(
        chat_head=_chat_req(rid=5),
        producer_stream=producer_stream,
    )
    await loop._next_episode_scene()  # ack — triggers compile
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task

    assert loop._show_ledger.recent(5) == []
