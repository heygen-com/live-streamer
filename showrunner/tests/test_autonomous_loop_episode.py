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
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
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
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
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

    def peek_at(self, offset: int) -> ChatRequest | None:
        # FakeChatQueue is single-head; offset 0 returns head, anything else None.
        return self._head if offset == 0 else None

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
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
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
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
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
    # Plan 7 — durable verdict store + idempotency flag (None ⇒ no persist).
    loop._verdict_store = None
    loop._episode_verdict_persisted = False
    loop._notifier = None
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
    # §7+§8 — new selector state fields
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._callback_enabled = True
    loop._autonomous_trending_on_empty = False  # existing tests assume reactive fallback when chat empty + no seed
    loop._planner = None  # streaming/trending tests stub author_transition so the planner client is unused
    loop._preflight_executor = None
    loop._episode_client = None  # §7+§8 — separate text client for transitions; None falls back to template
    loop._episode_in_transitions = False  # §7+§8 — transition-window divergence-guard suppressor
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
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

    # §7+§8 — compile-ahead sets `_episode_in_transitions = True` during
    # compile to suppress divergence while the visible browser catches up
    # to a freshly-updated `_episode_repo_url`. By the time we're in mid-
    # roast (scene 1 streaming), `_mark_completed` for the ack scene would
    # have cleared the flag (its projected_url matched the chat repo URL).
    # The test doesn't run the watcher loop, so simulate the post-
    # transition state by clearing it manually.
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0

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

    def peek_at(self, offset: int) -> ChatRequest | None:
        return self._heads[offset] if 0 <= offset < len(self._heads) else None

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


# ─── Plan 7: durable verdict persistence on verdict-scene serve ────


class _FakeVerdictStore:
    """Just enough to assert what gets persisted. Mirrors VerdictStore's
    `record(*, repo, score, verdict_line, submitter)` signature so the
    wiring exercises the real call shape."""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, *, repo, score, verdict_line="", submitter=None, **_):
        self.records.append({
            "repo": repo,
            "score": score,
            "verdict_line": verdict_line,
            "submitter": submitter,
        })
        return True


def _completed_loop_with_store(
    *, repo_url: str, score: int, line: str, submitter: str | None,
) -> "AutonomousLoop":
    """Minimal AutonomousLoop pre-populated for `_mark_completed` calls.

    Lifecycle revised 2026-05-28: persist fires on COMPLETION, not on
    serve. So tests construct a loop with the episode state already
    populated (as if the verdict scene had just been pushed) and then
    call `_mark_completed` with a `_PushedScene(title="verdict", …)`.
    Live measurement showed serve-time persist fired the leaderboard
    reveal ~45s BEFORE the avatar actually spoke the score; mark-
    completed fires within 0-3s of the spoken score."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._emit_debug = lambda *_a, **_kw: None
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_repo_url = repo_url
    loop._episode_submitter = submitter
    loop._episode_verdict = Verdict(score=score, line=line)
    loop._verdict_store = _FakeVerdictStore()
    loop._episode_verdict_persisted = False
    return loop


def _verdict_pushed_scene(*, repo_url: str) -> "object":
    """A `_PushedScene` with title='verdict' and projected_url=repo_url
    so `_mark_completed` runs the persist path."""
    from showrunner.autonomous_loop import _PushedScene
    return _PushedScene(
        segment_id="seg-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        spoken_text="…",
        estimated_speech_sec=20.0,
        projected_url=repo_url,
    )


def test_verdict_persisted_when_verdict_scene_completes() -> None:
    """The leaderboard row is written when the verdict-titled scene's
    `_mark_completed` fires — NOT when it was served. Verifies the
    2026-05-28 fix that aligns the leaderboard reveal with the spoken
    score instead of 45s ahead of it."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=33, line="Needs receipts.", submitter="alex",
    )
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))

    assert len(loop._verdict_store.records) == 1
    rec = loop._verdict_store.records[0]
    assert rec["repo"] == "foo/bar"
    assert rec["score"] == 33
    assert rec["verdict_line"] == "Needs receipts."
    assert rec["submitter"] == "alex"
    assert loop._episode_verdict_persisted is True


def test_verdict_NOT_persisted_when_verdict_scene_never_completes() -> None:
    """The whole point of moving persist to `_mark_completed`: if URL
    divergence drops the verdict scene BEFORE completion, no row is
    written. Pre-fix this leaked a row for a verdict the audience
    never heard (serve-time persist fired even when the scene was
    later dropped from the deque)."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=33, line="x", submitter=None,
    )
    # Simulate cut-short: claim scene completes, then divergence clears
    # the deque before the verdict scene reaches _mark_completed.
    from showrunner.autonomous_loop import _PushedScene
    claim_pushed = _PushedScene(
        segment_id="seg-claim", target_actions=0, pushed_at=0.0,
        title="claim", used_fallback=False, spoken_text="…",
        estimated_speech_sec=20.0,
        projected_url="https://github.com/foo/bar",
    )
    loop._mark_completed(claim_pushed)
    # No verdict completion → no record written.
    assert loop._verdict_store.records == []
    assert loop._episode_verdict_persisted is False


def test_verdict_not_persisted_when_no_store_wired() -> None:
    """Reactive-only runs construct AutonomousLoop without a store. The
    persist path must skip silently when `_verdict_store is None`."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=10, line="x", submitter=None,
    )
    loop._verdict_store = None  # simulate no store wired

    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    # No crash, no implicit record-keeping anywhere — silent skip.


def test_verdict_persists_only_once_per_episode_via_flag() -> None:
    """If `_persist_episode_verdict` is invoked twice (defensive — e.g.
    a future code path also calls it, or two cues complete the same
    verdict scene), only ONE record lands. Pins the idempotency flag."""
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=50, line="Y", submitter=None,
    )
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    # Direct double-invocation of the helper:
    loop._persist_episode_verdict()
    loop._persist_episode_verdict()
    assert len(loop._verdict_store.records) == 1


def test_only_verdict_titled_scene_completion_persists() -> None:
    """A non-verdict scene's `_mark_completed` MUST NOT trigger persist.
    Pin the title-gate so a future refactor doesn't accidentally fire
    persist on claim/install/etc. completions."""
    from showrunner.autonomous_loop import _PushedScene
    loop = _completed_loop_with_store(
        repo_url="https://github.com/foo/bar",
        score=77, line="Solid.", submitter=None,
    )
    for title in ("claim", "install", "examples", "demo", "activity"):
        pushed = _PushedScene(
            segment_id=f"seg-{title}", target_actions=0, pushed_at=0.0,
            title=title, used_fallback=False, spoken_text="…",
            estimated_speech_sec=20.0,
            projected_url="https://github.com/foo/bar",
        )
        loop._mark_completed(pushed)
    assert loop._verdict_store.records == []  # nothing persisted yet
    assert loop._episode_verdict_persisted is False

    # Now complete the verdict scene → persist fires.
    loop._mark_completed(_verdict_pushed_scene(repo_url=loop._episode_repo_url))
    assert len(loop._verdict_store.records) == 1
    assert loop._verdict_store.records[0]["score"] == 77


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


# ─── Plan §7+§8 Task 10: _EpisodeSource shape (types only) ─────────────

from showrunner.autonomous_loop import _EpisodeSource
from showrunner.episode_transitions import TransitionKind


def test_episode_source_has_transition_field_required() -> None:
    src = _EpisodeSource(
        transition=TransitionKind.DIRECT_ACK,
        url="https://github.com/owner/repo",
        submitter=None,
        chat_request_id=None,
        nav_scene=None,
    )
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.transition_scenes == ()
    assert src.collapsed_chat_request_ids == ()
    assert src.prior_summary is None
    assert src.bad_url is False


def test_episode_source_carries_callback_modifier_fields() -> None:
    from showrunner.show_ledger import EpisodeSummary as _ES
    from showrunner.episode_author import Scene as _Scene

    prepended = (_Scene(beat="callback", narration="ari we already did this.", cue_intents=()),)
    src = _EpisodeSource(
        transition=TransitionKind.GOOGLE_ACK,
        url="https://github.com/owner/repo",
        submitter="bryn",
        chat_request_id=42,
        nav_scene=None,
        transition_scenes=prepended,
        prior_summary=_ES(repo="owner/repo", score=28, verdict_line="x"),
        collapsed_chat_request_ids=(11, 12),
    )
    assert src.transition_scenes == prepended
    assert src.collapsed_chat_request_ids == (11, 12)
    assert src.prior_summary.repo == "owner/repo"


# ─── Plan §7+§8 Task 12: trending preflight ────────────────────────────

from showrunner.trending_map import TrendingEntry as _TEntry, TrendingMap as _TMap


def _preflight_loop(*, chat_empty: bool = True, seeded: bool = True,
                    autonomous: bool = True, has_preflight_executor: bool = True):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    class _Q:
        def peek_head(self): return None if chat_empty else "any"
        def peek_at(self, _o): return self.peek_head() if _o == 0 else None
    loop._chat_queue = _Q()
    loop._show_ledger = type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset(),
        "render": lambda self, n=4: "",
    })()
    loop._episode_seeded = seeded
    loop._autonomous_trending_on_empty = autonomous
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._preflight_executor = "exec" if has_preflight_executor else None
    import time as _t
    loop._clock = _t.monotonic
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_fires_when_all_conditions_met(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()

    async def fake_preflight():
        return _TMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is not None
    await loop._trending_preflight_task
    # After preflight ran, the map is cached (or None on failure).
    assert loop._pending_trending_map is not None  # empty map is still a "ran successfully" signal


def test_maybe_kick_trending_preflight_skips_when_chat_nonempty() -> None:
    loop = _preflight_loop(chat_empty=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_not_seeded() -> None:
    loop = _preflight_loop(seeded=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_disabled() -> None:
    loop = _preflight_loop(autonomous=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_already_cached() -> None:
    loop = _preflight_loop()
    loop._pending_trending_map = _TMap(entries=(), period="today")
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_without_preflight_executor() -> None:
    loop = _preflight_loop(has_preflight_executor=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_is_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()
    import asyncio as _aio
    started = _aio.Event()
    release = _aio.Event()
    call_count = {"n": 0}

    async def fake_preflight():
        call_count["n"] += 1
        started.set()
        await release.wait()
        return _TMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    await started.wait()
    loop._maybe_kick_trending_preflight()  # second call while first in flight
    release.set()
    await loop._trending_preflight_task
    assert call_count["n"] == 1


@pytest.mark.asyncio
async def test_preflight_trending_filters_against_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preflight task filters trending entries against ShowLedger.recent_slugs."""
    loop = _preflight_loop()
    loop._show_ledger = type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset({"a/one"}),
        "render": lambda self, n=4: "",
    })()

    raw_map = _TMap(
        entries=(
            _TEntry(repo_slug="a/one", repo_url="x", headline_text="x", description="d",
                    selector="s", rank=1, language="Py"),
            _TEntry(repo_slug="b/two", repo_url="x", headline_text="x", description="d",
                    selector="s", rank=2, language="Py"),
        ),
        period="today",
    )

    from showrunner.episode_capture import TrendingBundle
    from showrunner.browser_director import PageSnapshot

    snap = PageSnapshot(
        url="https://github.com/trending", title="t",
        visible_text="", viewport_text="", viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=raw_map,
    )
    bundle = TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=raw_map)

    async def fake_capture(executor):
        return bundle

    monkeypatch.setattr("showrunner.autonomous_loop.capture_trending", fake_capture, raising=False)

    result = await loop._preflight_trending()
    assert [e.repo_slug for e in result.entries] == ["b/two"]


# ─── Plan §7+§8 Task 13: compile-ahead trigger ─────────────────────────

import time as _time_mod


def _compile_ahead_loop():
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._episode_stream_complete = True
    loop._episode_scenes = deque()
    loop._episode_stream_task = None
    from unittest.mock import AsyncMock as _AM
    loop._episode_producer_stream = _AM()  # truthy
    loop._episode_producer = None
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_at_low_runway(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


def test_maybe_kick_compile_ahead_no_fire_above_runway_threshold() -> None:
    loop = _compile_ahead_loop()
    loop._maybe_kick_compile_ahead(runway_sec=60.0)
    assert loop._episode_stream_task is None


def test_maybe_kick_compile_ahead_no_fire_with_multiple_scenes_pending() -> None:
    """Threshold relaxed 2026-05-28 to deque<=1 — fires when ONE scene
    is left so the next compile completes during that scene's audio.
    Still blocks when 2+ scenes remain (plenty of audio in the queue,
    defer the LLM call to avoid wasted work)."""
    loop = _compile_ahead_loop()
    loop._episode_scenes.append("scene-a")
    loop._episode_scenes.append("scene-b")
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is None


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_with_one_scene_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """The critical case: when the last scene is still queued (about to
    play), kick the compile so the next episode's transitions land just
    as the last scene's audio ends. Pre-fix this only fired with deque
    empty → 45s+ of dead air verified live 2026-05-28."""
    loop = _compile_ahead_loop()
    loop._episode_scenes.append("last-scene")
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is not None
    import asyncio as _aio
    await _aio.sleep(0)
    await _aio.sleep(0)
    assert called["n"] == 1


def test_maybe_kick_compile_ahead_no_fire_if_stream_in_flight() -> None:
    loop = _compile_ahead_loop()
    loop._episode_stream_complete = False
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is None


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    import asyncio as _aio
    started = _aio.Event()
    release = _aio.Event()
    calls = {"n": 0}

    async def fake_compile():
        calls["n"] += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    await started.wait()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    release.set()
    await loop._episode_stream_task
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_returns_within_10ms(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    import asyncio as _aio

    async def fake_compile():
        await _aio.sleep(0.5)  # would block far longer than 10ms if awaited

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    t0 = _time_mod.monotonic()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    elapsed = _time_mod.monotonic() - t0
    assert elapsed < 0.01, f"expected fire-and-forget under 10ms, got {elapsed*1000:.2f}ms"
    # don't leave the background task hanging
    loop._episode_stream_task.cancel()
    try:
        await loop._episode_stream_task
    except _aio.CancelledError:
        pass


# ─── Plan §7+§8 Task 14: streaming compile dispatch ────────────────────


@pytest.mark.asyncio
async def test_streaming_compile_queues_transition_scenes_before_roast(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a chat GOOGLE_ACK source with no collapsed callbacks, the deque
    must contain [google_ack_scene, roast_scene_1, roast_scene_2, ...] in order."""
    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    google_scene = _Scene(beat="ack", narration="alex dropped next.js.", cue_intents=())

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/vercel/next.js",
            submitter="alex",
            chat_request_id=42,
            nav_scene=None,
            transition_scenes=(google_scene,),
        )

    async def fake_producer(url, *, memory=""):
        yield SegmentPlan(title="scene_1", narration="claim.", cues=(), source="episode")
        yield SegmentPlan(title="scene_2", narration="install.", cues=(), source="episode")
        yield Verdict(score=28, line="28/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    titles = [getattr(s, "title", getattr(s, "beat", "")) for s in list(loop._episode_scenes)]
    assert titles[0] == "ack"
    assert "scene_1" in titles and "scene_2" in titles


@pytest.mark.asyncio
async def test_streaming_compile_callback_rows_get_mark_skipped_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a CALLBACK was prepended (collapsed_chat_request_ids set),
    mark_skipped(reason='callback') fires for each ID after the stream completes."""
    skipped: list[tuple[int, str]] = []

    class _Q:
        def mark_skipped(self, row_id: int, reason: str) -> None:
            skipped.append((row_id, reason))
        def mark_fired(self, row_id: int) -> None: ...
        def peek_head(self): return None
        def peek_at(self, _o): return None

    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    loop._chat_queue = _Q()
    cb_scene = _Scene(beat="callback", narration="ari already did this.", cue_intents=())
    google_scene = _Scene(beat="ack", narration="bryn dropped...", cue_intents=())

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/x/y",
            submitter="bryn",
            chat_request_id=99,
            nav_scene=None,
            transition_scenes=(cb_scene, google_scene),
            collapsed_chat_request_ids=(11, 12),
        )

    async def fake_producer(url, *, memory=""):
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        yield Verdict(score=10, line="10/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    assert (11, "callback") in skipped
    assert (12, "callback") in skipped


@pytest.mark.asyncio
async def test_streaming_compile_trending_branch_uses_cached_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """TRENDING_BROWSE consults _pending_trending_map; calls produce_trending_pick
    to get (entry, pick_scene); then streams roast for entry.repo_url."""
    from showrunner.episode_author import Scene as _Scene
    loop = _streaming_loop()
    tm = _TMap(
        entries=(_TEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="kuzu-db / kuzu", description="Graph",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),),
        period="today",
    )
    loop._pending_trending_map = tm
    loop._preflight_executor = "exec"

    def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.TRENDING_BROWSE,
            url="",
            submitter=None,
            chat_request_id=None,
            nav_scene=None,
        )

    pick_scene = _Scene(beat="pick", narration="kuzu-db.", cue_intents=())
    browse_scene = _Scene(beat="browse", narration="chat is quiet.", cue_intents=())

    # produce_trending_pick now returns (entry, browse_scene, pick_scene)
    # — a single LLM call yields both transition scenes (de-duped 2026-05-28).
    async def fake_pick(executor, client, memory):
        return tm.entries[0], browse_scene, pick_scene

    async def fake_producer(url, *, memory=""):
        assert url == "https://github.com/kuzu-db/kuzu"
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        yield Verdict(score=50, line="50/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer
    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)

    await loop._compile_next_episode_streaming()
    if loop._episode_stream_task is not None:
        await loop._episode_stream_task
    titles = [getattr(s, "title", getattr(s, "beat", "")) for s in list(loop._episode_scenes)]
    assert "browse" in titles
    assert "pick" in titles
    # After consumption, the cache is cleared.
    assert loop._pending_trending_map is None


# ─── §7+§8 fix-up: visit_link balanced scenes don't block ──────────────


from showrunner.autonomous_loop import (
    _scene_blocks_additional_push,
    _scene_blocks_preplanning,
    _scene_returns_to_origin,
)
from showrunner.cues import BrowserCue as _BC
from showrunner.segment_plan import SegmentCue as _SC, SegmentPlan as _SP


def _plan(cues, *, source: str = "episode") -> _SP:
    return _SP(title="t", narration="n", cues=tuple(cues), source=source)


def _cue(op: str, target: str = "") -> _SC:
    return _SC(anchor="x", cue=_BC(op=op, target=target or None))


def test_scene_returns_to_origin_no_page_change() -> None:
    plan = _plan([_cue("highlight", "text=foo"), _cue("point", "text=bar")])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_new_tab_plus_close_tab_balanced() -> None:
    plan = _plan([
        _cue("point", 'css=a[href="x"]'),
        _cue("new_tab", "https://example.com"),
        _cue("close_tab"),
    ])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_click_plus_back_balanced() -> None:
    plan = _plan([
        _cue("click", "css=a"),
        _cue("back"),
    ])
    assert _scene_returns_to_origin(plan) is True


def test_scene_returns_to_origin_bare_navigate_is_not_balanced() -> None:
    plan = _plan([_cue("navigate", "https://other.example.com")])
    assert _scene_returns_to_origin(plan) is False


def test_scene_blocks_additional_push_false_for_balanced_visit_link() -> None:
    """Regression for 2026-05-28 50s blackout: demo scene with
    new_tab+close_tab blocked the pusher from serving examples/activity/
    verdict. Fix: balanced visit_link round-trips don't block."""
    plan = _plan([
        _cue("point", 'css=a[href="https://play.ruff.rs/"]'),
        _cue("new_tab", "https://play.ruff.rs/"),
        _cue("close_tab"),
    ])
    assert _scene_blocks_additional_push(plan) is False


def test_scene_blocks_additional_push_true_for_one_way_navigate() -> None:
    """A bare navigate (no return) still blocks — the page genuinely changes."""
    plan = _plan([_cue("navigate", "https://github.com/other/repo")])
    assert _scene_blocks_additional_push(plan) is True


def test_scene_blocks_preplanning_false_for_balanced_visit_link() -> None:
    """Same exemption applied to preplanning."""
    plan = _plan([
        _cue("click", 'css=a[href="/docs"]'),
        _cue("back"),
    ])
    assert _scene_blocks_preplanning(plan) is False


def test_scene_blocks_preplanning_true_for_one_way_click_handoff() -> None:
    """A click-into-link without a follow-up back still blocks preplanning."""
    plan = _plan([_cue("click", 'css=a[href="/elsewhere"]')], source="episode")
    assert _scene_blocks_preplanning(plan) is True


# ─── §7+§8 fix-up: trending browse + pick need REAL nav/click cues ─────

from showrunner.autonomous_loop import (
    _build_trending_browse_segment,
    _build_trending_pick_segment,
)
from showrunner.episode_author import Scene as _AuthScene


def test_browse_segment_has_early_anchored_navigate_to_trending() -> None:
    """Without this cue the visible browser stays on the previous repo
    and the divergence guard cancels the next episode after 1 scene.

    Anchored EARLY (revised 2026-05-28): late-anchored navigate cues
    miss when word_tracker hits prefix_timeout — verified live, the
    MoneyPrinterTurbo run dropped 7 scenes because the navigate marker
    at char_offset=295/304 never reached the executor. Firing the
    navigate near the start gives the page ~10-15s to load before the
    pick scene speaks."""
    scene = _AuthScene(
        beat="browse",
        narration="Chat is quiet. Let's see what's hot today.",
        cue_intents=(),
    )
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    ops = [c.cue.op for c in seg.cues]
    assert "navigate" in ops
    navigate = next(c for c in seg.cues if c.cue.op == "navigate")
    assert navigate.cue.target == "https://github.com/trending"
    # Anchor must be a substring of the narration so word_tracker can
    # bind it to a real spoken word.
    assert navigate.anchor.lower() in scene.narration.lower()
    # Anchor must be in the FIRST half of the narration so the navigate
    # fires before drift accumulates and prefix_timeout fires.
    idx = scene.narration.lower().find(navigate.anchor.lower())
    assert idx < len(scene.narration) // 2, (
        f"navigate anchor {navigate.anchor!r} at offset {idx} should be "
        f"in the first half of narration ({len(scene.narration)} chars)"
    )


def test_pick_segment_has_late_anchored_click_on_entry_selector() -> None:
    scene = _AuthScene(
        beat="pick",
        narration="kuzu-db slash kuzu — embedded graph DB. Worth a look.",
        cue_intents=(),
    )
    selector = 'css=a[href$="/kuzu-db/kuzu"]'
    seg = _build_trending_pick_segment(scene, selector)
    ops = [c.cue.op for c in seg.cues]
    assert "click" in ops
    click = next(c for c in seg.cues if c.cue.op == "click")
    assert click.cue.target == selector
    assert click.anchor.lower() in scene.narration.lower()


def test_browse_and_pick_segments_have_source_transition() -> None:
    """Transition source label so the pusher / debug surface can tell
    these apart from roast scenes."""
    browse = _build_trending_browse_segment(
        _AuthScene(beat="browse", narration="x. let's see.", cue_intents=()),
        "https://github.com/trending",
    )
    pick = _build_trending_pick_segment(
        _AuthScene(beat="pick", narration="y. ahead.", cue_intents=()),
        'css=a[href$="/a/b"]',
    )
    assert browse.source == "transition"
    assert pick.source == "transition"


# ─── §7+§8 fix-up: divergence guard suppressed while in transitions ────


def _divergence_loop() -> "AutonomousLoop":
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._safe_visible_url = lambda: "https://github.com/astral-sh/ruff"  # still on prev episode
    loop._episode_in_transitions = False
    loop._episode_in_transitions_set_at = None
    loop._episode_transition_max_sec = 90.0
    return loop


def test_episode_url_diverged_returns_true_when_url_mismatches_normally() -> None:
    loop = _divergence_loop()
    assert loop._episode_url_diverged() is True


def test_episode_url_diverged_returns_false_when_in_transitions() -> None:
    """The flag protects the codecrafters/markitdown-style early cancel:
    while browse + pick are pending the visible URL HASN'T caught up yet,
    so the URL mismatch is expected — must not cancel."""
    loop = _divergence_loop()
    loop._episode_in_transitions = True
    assert loop._episode_url_diverged() is False


def test_episode_url_diverged_returns_false_when_episode_url_empty() -> None:
    loop = _divergence_loop()
    loop._episode_repo_url = ""
    assert loop._episode_url_diverged() is False


# ─── 2026-05-28 fix: in_transitions safety timeout ────────────────────


def test_in_transitions_safety_timeout_force_clears_after_max_sec() -> None:
    """Live run on 2026-05-28 dropped 39 scenes across 9 episodes because
    the stream's finally block cleared `_episode_in_transitions` ~30s into
    the avatar's ~90s narration — before the click cue had fired.

    The fix: don't clear in finally on stream SUCCESS (let _mark_completed
    clear when visible arrives). To guard against a TRULY broken
    transition (executor crash, 404), `_episode_url_diverged` force-
    clears the flag after `_episode_transition_max_sec`."""
    loop = _divergence_loop()
    # Flag is True; set wall-clock 91s ago to simulate a stuck transition
    # — visible never arrived at the expected URL.
    clock = [1000.0]
    loop._clock = lambda: clock[0]
    loop._episode_in_transitions = True
    loop._episode_in_transitions_set_at = 1000.0
    loop._episode_transition_max_sec = 90.0

    # Within the window: divergence stays False (transition still expected).
    clock[0] = 1085.0  # 85s elapsed — under the 90s cap
    assert loop._episode_url_diverged() is False
    assert loop._episode_in_transitions is True  # flag preserved

    # Past the safety cap: force-clear AND fall through to normal check.
    # `_safe_visible_url` returns the previous repo (not _episode_repo_url),
    # so divergence reports True after the safety force-clear.
    clock[0] = 1095.0  # 95s elapsed — past the cap
    assert loop._episode_url_diverged() is True
    assert loop._episode_in_transitions is False  # safety-cleared
    assert loop._episode_in_transitions_set_at is None


def test_in_transitions_within_window_no_force_clear() -> None:
    """Up until `_episode_transition_max_sec` the flag must stay set
    even when the URL doesn't yet match — that's the WHOLE POINT of
    the flag (allow the transition cues time to fire)."""
    loop = _divergence_loop()
    clock = [500.0]
    loop._clock = lambda: clock[0]
    loop._episode_in_transitions = True
    loop._episode_in_transitions_set_at = 500.0
    loop._episode_transition_max_sec = 90.0

    # 0s, 30s, 60s, 89s — all within the window
    for elapsed in (0, 30, 60, 89):
        clock[0] = 500.0 + elapsed
        assert loop._episode_url_diverged() is False, f"diverged too early at {elapsed}s"
        assert loop._episode_in_transitions is True


# ─── §7+§8 fix-up: flag clears in _mark_completed when projected matches ──


def test_mark_completed_clears_transitions_flag_when_url_matches() -> None:
    """The pick segment's projected_url = entry.repo_url = _episode_repo_url.
    When it completes (audio done + click cue fired + browser arrived),
    `_mark_completed` clears the transitions flag, allowing the divergence
    guard to resume normal operation for roast scenes that follow."""
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._episode_in_transitions = True
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._emit_debug = lambda *_a, **_kw: None  # type: ignore[assignment]

    pushed = _PushedScene(
        segment_id="seg-pick",
        target_actions=0,
        pushed_at=0.0,
        title="pick",
        used_fallback=False,
        spoken_text="...",
        estimated_speech_sec=15.0,
        projected_url="https://github.com/codecrafters-io/build-your-own-x",
    )
    loop._mark_completed(pushed)
    assert loop._episode_in_transitions is False


def test_mark_completed_does_not_clear_flag_when_url_differs() -> None:
    """Previous-episode-last scene completing must NOT clear the flag
    (its projected_url is the OLD URL, not the new _episode_repo_url).
    The flag stays True so the divergence guard remains suppressed
    while the new transition scenes play."""
    from showrunner.autonomous_loop import _PushedScene
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._state = type("S", (), {"scenes_completed": 0, "consecutive_browser_failures": 0})()
    loop._event_log = type("E", (), {"append": lambda self, ev: None})()
    loop._config = AutonomousLoopConfig(episode_mode=True, memory_compact_every_n_scenes=999)
    loop._latest_memory = None
    loop._episode_in_transitions = True
    loop._episode_repo_url = "https://github.com/codecrafters-io/build-your-own-x"
    loop._emit_debug = lambda *_a, **_kw: None  # type: ignore[assignment]
    # The completing scene is title="verdict" so the new persist hook
    # runs on _mark_completed — fixture needs the persist-related attrs
    # even though the test isn't asserting persist behavior.
    loop._verdict_store = None
    loop._episode_verdict = None
    loop._episode_verdict_persisted = False
    loop._episode_submitter = None

    pushed = _PushedScene(
        segment_id="seg-prev-verdict",
        target_actions=0,
        pushed_at=0.0,
        title="verdict",
        used_fallback=False,
        spoken_text="...",
        estimated_speech_sec=15.0,
        projected_url="https://github.com/astral-sh/ruff",  # previous episode URL
    )
    loop._mark_completed(pushed)
    assert loop._episode_in_transitions is True  # still True — wait for pick


# ─── §7+§8 fix-up: transition narration over speech cap must auto-trim ───


def test_trending_browse_segment_trims_overlong_narration() -> None:
    """Regression for 2026-05-28: LLM authored a 40-second browse narration,
    compile_segment rejected it as too long, the scene was silently dropped
    via _record_planner_failure (no log line), the navigate cue vanished,
    visible browser stayed on the previous repo → pick's click failed →
    120s watcher timeout → divergence dropped the entire roast."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds

    # ~100 words at 2.5 wps → ~40 sec, well over the 26s cap. Same shape
    # as the actual live failure (enumerating trending repos).
    long_narration = (
        "GitHub trending today's docket fifteen repos quick scan "
        "MoneyPrinterTurbo a thing called taste-skill stop-slop another "
        "thing called stop-slop but different an open-source Salesforce "
        "free domains in HTML an English learning guide that has been "
        "trending since two thousand nineteen markitdown from Microsoft "
        "and then like six consecutive agent harness skill framework "
        "methodology repos that are basically the same README wearing "
        "different hats. This is a support group for people who want to "
        "ship a CLAUDE.md file and call it a product."
    )
    assert estimate_speech_seconds(long_narration) > MAX_SEGMENT_SPEECH_SEC

    scene = _AScene(beat="browse", narration=long_narration, cue_intents=())
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    # Trimmed to within cap (with safety margin).
    assert estimate_speech_seconds(seg.narration) <= MAX_SEGMENT_SPEECH_SEC
    # Anchor must still resolve in the trimmed text (compile_segment would
    # reject otherwise).
    from showrunner.segment_plan import compile_segment
    compile_segment(seg)  # raises if anchor not found OR too long


def test_trending_pick_segment_trims_overlong_narration() -> None:
    """Same protection for the pick scene — the LLM tends to overshoot
    when there are many trending entries to choose from."""
    from showrunner.autonomous_loop import _build_trending_pick_segment
    from showrunner.episode_author import Scene as _AScene
    from showrunner.segment_plan import MAX_SEGMENT_SPEECH_SEC, compile_segment, estimate_speech_seconds

    long_narration = ("Pick rank four no language. " * 30)  # ~150 words → ~60s
    assert estimate_speech_seconds(long_narration) > MAX_SEGMENT_SPEECH_SEC

    scene = _AScene(beat="pick", narration=long_narration, cue_intents=())
    seg = _build_trending_pick_segment(scene, 'css=a[href$="/x/y"]')
    assert estimate_speech_seconds(seg.narration) <= MAX_SEGMENT_SPEECH_SEC
    compile_segment(seg)


def test_short_transition_narration_is_left_alone() -> None:
    """No trimming when narration already fits."""
    from showrunner.autonomous_loop import _build_trending_browse_segment
    from showrunner.episode_author import Scene as _AScene

    short = "Chat is quiet. Let's see what's hot today."
    scene = _AScene(beat="browse", narration=short, cue_intents=())
    seg = _build_trending_browse_segment(scene, "https://github.com/trending")
    assert seg.narration == short  # untouched
