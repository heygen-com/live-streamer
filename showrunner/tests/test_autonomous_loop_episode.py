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
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None  # Plan 5: chat submitter (None for seed)
    loop._on_debug_event = None
    loop._safe_visible_url = lambda: seed  # live URL matches the episode repo
    return loop


def _seg(title: str) -> SegmentPlan:
    return SegmentPlan(title=title, narration=f"{title} narration long enough to count here.", cues=(), source="episode")


@pytest.mark.asyncio
async def test_next_episode_scene_serves_scenes_in_order_one_producer_call() -> None:
    calls = {"n": 0}

    async def producer(url):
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
    async def producer(url):
        return ProducedEpisode(segments=[_seg("only")], verdict=Verdict(score=10, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert (await loop._next_episode_scene()).plan.title == "only"   # episode scene
    # queue now empty; seed already used -> no url -> None -> reactive fallback
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_returns_empty() -> None:
    async def producer(url):
        return ProducedEpisode(segments=[], verdict=Verdict(score=0, line="x"), repo_url=url)

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # empty grounding -> reactive


@pytest.mark.asyncio
async def test_next_episode_scene_falls_back_when_producer_raises() -> None:
    async def producer(url):
        raise RuntimeError("capture failed")

    loop = _episode_loop(producer)
    assert await loop._next_episode_scene() is None  # exception -> reactive


@pytest.mark.asyncio
async def test_url_divergence_clears_queue_and_falls_back() -> None:
    async def producer(url):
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
    loop._episode_scenes = deque()
    loop._episode_repo_url = ""
    loop._episode_seeded = False
    loop._episode_verdict = None
    loop._episode_submitter = None
    loop._on_debug_event = None
    # divergence guard reads this; the seeding tests stay on the episode page.
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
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

    async def producer(url):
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
    async def producer(url):  # pragma: no cover - must not run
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
    async def producer(url):  # pragma: no cover - must not run
        raise AssertionError("no chat, no seed -> no production")

    loop = _seeding_loop(chat_head=None, producer=producer, seed="")
    assert await loop._next_episode_scene() is None


@pytest.mark.asyncio
async def test_seed_used_when_chat_empty() -> None:
    """No chat head but a seed URL ⇒ produce the seed episode (no ack scene)."""
    async def producer(url):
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
    async def producer(url):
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
    async def producer(url):
        raise RuntimeError("capture failed")

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)
    first = await loop._next_episode_scene()
    # producer failed -> episode_empty path -> NO ack queued either.
    # (We don't want a bare ack with no roast; reactive picks back up.)
    assert first is None
    # mark_fired was NOT called (no scenes queued => no firing recorded).
    assert loop._chat_queue.fired == []
    assert loop._chat_queue.skipped == []
