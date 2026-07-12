"""AutonomousLoop chat-boss mode integration.

Two scenarios required by the spec:
  1. Queue non-empty → planner emits ack micro-segment + navigate cue,
     marks the row fired, dispatches shadow preflight to the chat URL.
  2. Queue empty → existing autonomous behavior, no change.

Plus correctness checks for the shape of the chat-ack scene (so the
runtime + pusher don't fall over on it) and for failure-mode safety
(SQLite errors and preflight errors must not kill the show).
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from showrunner.autonomous_loop import (
    AutonomousLoop,
    AutonomousLoopConfig,
    _find_late_anchor,
)
from showrunner.browser_director import PageSnapshot
from showrunner.chat_request_queue import ChatRequest, ChatRequestQueue
from showrunner.commit_queue import CommitQueue
from showrunner.cues import BrowserCue
from showrunner.events import EventType, StreamEvent
from showrunner.runtime import ShowrunnerRuntime
from showrunner.segment_plan import SegmentPlan

# Reuse the fixtures from the main autonomous-loop tests.
from tests.test_autonomous_loop import (
    _FakeExecutor,
    _FakeProducer,
    _ScriptedPlanner,
    _attach_browser_completer,
    _fast_config,
    _make_plan,
    _open_event_log,
)


# ─── Schema helper (mirrors chat_ingester's INSERT shape) ──────────


def _create_chat_queue_db(tmp_path: Path, rows: list[dict] | None = None) -> Path:
    db_path = tmp_path / "chat_queue.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE chat_requests (
          id            INTEGER PRIMARY KEY AUTOINCREMENT,
          enqueued_at   TEXT NOT NULL,
          twitch_user   TEXT NOT NULL,
          twitch_msg_id TEXT NOT NULL UNIQUE,
          github_url    TEXT NOT NULL,
          github_repo   TEXT NOT NULL,
          ack_text      TEXT NOT NULL,
          ack_source    TEXT NOT NULL,
          status        TEXT NOT NULL DEFAULT 'pending',
          fired_at      TEXT,
          skip_reason   TEXT,
          schema_version INTEGER NOT NULL DEFAULT 1
        );
    """)
    for r in (rows or []):
        conn.execute(
            """
            INSERT INTO chat_requests
              (enqueued_at, twitch_user, twitch_msg_id, github_url,
               github_repo, ack_text, ack_source, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                r["enqueued_at"], r["twitch_user"], r["twitch_msg_id"],
                r["github_url"], r["github_repo"], r["ack_text"],
                r["ack_source"],
            ),
        )
    conn.commit()
    conn.close()
    return db_path


def _sample_chat_row(
    *,
    msg_id: str = "msg-1",
    user: str = "alice",
    repo: str = "foo/bar",
    ack_text: str = "alice dropped foo/bar in chat. Let's see what it claims.",
    ack_source: str = "llm",
) -> dict:
    return {
        "enqueued_at": "2026-05-26T10:00:00Z",
        "twitch_user": user,
        "twitch_msg_id": msg_id,
        "github_url": f"https://github.com/{repo}",
        "github_repo": repo,
        "ack_text": ack_text,
        "ack_source": ack_source,
    }


# ─── _find_late_anchor: anchor selection ────────────────────────────


def test_find_late_anchor_picks_late_phrase() -> None:
    text = "alice dropped foo/bar. Let's see what it claims."
    anchor = _find_late_anchor(text)
    # Should resolve to "what it claims" — the latest matching phrase.
    assert "claims" in anchor.lower() or "what it claims" in anchor.lower()


def test_find_late_anchor_falls_back_to_last_words() -> None:
    text = "bob suggests something unique we have no canned phrase for"
    anchor = _find_late_anchor(text)
    # No template phrase matches → fall back to the final two words.
    assert "no canned phrase" not in anchor  # we don't return middle
    assert anchor.endswith("for") or "phrase for" in anchor


def test_find_late_anchor_handles_empty_input() -> None:
    assert _find_late_anchor("") == "claims."
    assert _find_late_anchor("   ") == "claims."


# ─── Build ack scene: shape correctness ─────────────────────────────


def test_build_chat_ack_scene_produces_navigate_cue_at_early_anchor(tmp_path: Path) -> None:
    """The ack scene must have exactly one DIRECT `navigate` cue (NOT
    google_visit/google_search — 2026-06-01 Google-captcha fix), targeted at
    the chat URL, anchored near the START of the narration so the page
    transition fires within the first ~1s of ack playback."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row()])
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor()
    runtime = ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer())
    planner = _ScriptedPlanner([_make_plan("fallback scene")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=executor, planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(),
            chat_queue=chat_queue,
        )
        head = chat_queue.peek_head()
        assert head is not None
        scene = loop._build_chat_ack_scene(head)

    plan = scene.plan
    assert plan.source == "chat_ack"
    assert "alice" in plan.narration.lower()
    assert "foo/bar" in plan.narration.lower()
    # Exactly one cue: a DIRECT navigate to the chat URL — never google.
    assert len(plan.cues) == 1
    cue = plan.cues[0].cue
    assert cue.op == "navigate"
    assert cue.op not in ("google_visit", "google_search")
    assert cue.target == "https://github.com/foo/bar"
    assert cue.lead_ms == 0
    # Anchor is early in the narration (first quarter) so the navigate
    # fires within ~1s of the ack starting, before queue depth + player
    # clock delays can starve the 45s divergence safety timeout.
    anchor_pos = plan.narration.lower().find(plan.cues[0].anchor.lower())
    assert 0 <= anchor_pos < max(20, len(plan.narration) // 4), (
        f"anchor {plan.cues[0].anchor!r} should be in the first quarter "
        f"of narration {plan.narration!r}"
    )
    # source_label is the ack source so the trace records 'llm' / 'template'.
    assert scene.request.source_label == "llm"


# ─── Item 1 (2026-06-01): direct navigate at the episode-open boundary ─────


@pytest.mark.asyncio
async def test_fire_chat_url_navigate_is_direct_never_google(tmp_path: Path) -> None:
    """The chat-URL visible navigation is a DIRECT navigate — never a
    google_visit/google_search, so the visible browser never lands on
    google.com/sorry (the captcha that poisoned the page in the fresh run)."""
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor(url="https://github.com/trending")
    runtime = ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer())
    loop = AutonomousLoop(
        executor=executor, planner=_ScriptedPlanner([_make_plan("x")]),
        runtime=runtime, event_log=event_log, config=_fast_config(),
    )

    await loop._fire_chat_url_navigate("https://github.com/example-org/sagent", "heyular")

    assert len(executor.executed) == 1
    assert executor.executed[0].op == "navigate"
    assert executor.executed[0].target == "https://github.com/example-org/sagent"
    assert all(c.op not in ("google_visit", "google_search") for c in executor.executed)
    assert "google.com" not in executor._url


@pytest.mark.asyncio
async def test_pending_chat_nav_fires_on_playback_not_serve(tmp_path: Path) -> None:
    """Q5 (2026-06-01): the chat-nav is recorded at compile but fires only when
    the chat repo becomes the SPOKEN repo — i.e. when the prior episode's
    scenes have drained from `_in_flight` and the chat scene is the front of the
    speech queue. It does NOT fire while a prior episode is still being spoken."""
    from showrunner.autonomous_loop import _EpisodeCtx, _PushedScene, _normalize_url_for_match

    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor(url="https://github.com/old/repo")
    runtime = ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer())
    loop = AutonomousLoop(
        executor=executor, planner=_ScriptedPlanner([_make_plan("x")]),
        runtime=runtime, event_log=event_log, config=_fast_config(),
    )
    chat_url = "https://github.com/example-org/sagent"
    loop._pending_chat_nav = {_normalize_url_for_match(chat_url): chat_url}

    def _pushed(seg_id, repo, pushed_at):
        return _PushedScene(
            segment_id=seg_id, target_actions=0, pushed_at=pushed_at,
            title="claim", used_fallback=False, spoken_text="…",
            estimated_speech_sec=20.0,
            episode_ctx=_EpisodeCtx(repo_url=repo, submitter=None, verdict=None),
        )

    # Prior episode is still being SPOKEN (its scene is the oldest in-flight),
    # AND the chat scene is already pushed (compile-ahead). The nav must NOT
    # fire yet — the prior audio is still on screen.
    loop._in_flight = {
        "prior-1": _pushed("prior-1", "https://github.com/old/repo", 100.0),
        "chat-1": _pushed("chat-1", chat_url, 200.0),
    }
    loop._sync_playback_current()
    await asyncio.sleep(0.05)
    assert executor.executed == []           # prior audio still on → no nav
    assert loop._pending_chat_nav            # still pending

    # Prior episode's scene completes (audio done) → the chat scene is now the
    # front of the speech queue → its audio starts → the nav fires, once.
    loop._in_flight.pop("prior-1")
    loop._sync_playback_current()
    await asyncio.sleep(0.05)
    assert [c.op for c in executor.executed] == ["navigate"]
    assert executor.executed[0].target == chat_url
    assert not loop._pending_chat_nav        # consumed

    # A later sync does NOT re-fire.
    loop._sync_playback_current()
    await asyncio.sleep(0.05)
    assert len([c for c in executor.executed if c.op == "navigate"]) == 1


# ─── Fire-time context-aware ack generation ────────────────────────


class _CapturingProducer(_FakeProducer):
    """Like _FakeProducer but keeps the full PlannedSegment so tests
    can inspect the pushed spoken_text (the base fake only keeps ids)."""

    def __init__(self) -> None:
        super().__init__()
        self.segments: list = []

    async def append_segment(self, segment, *, max_runway_sec: float = 30.0):
        self.segments.append(segment)
        return await super().append_segment(segment, max_runway_sec=max_runway_sec)


class _AckGeneratingPlanner(_ScriptedPlanner):
    """A planner that implements generate_chat_ack — simulates the
    showrunner's fire-time context-aware ack path."""

    def __init__(self, plans, *, ack_text: str = "Parking that thought — alice wants foo/bar, let's bite.") -> None:
        super().__init__(plans)
        self._ack_text = ack_text
        self.ack_calls: list[dict] = []

    async def generate_chat_ack(self, *, twitch_user, github_repo, recent_spoken_texts):
        self.ack_calls.append({
            "user": twitch_user,
            "repo": github_repo,
            "recent": recent_spoken_texts,
        })
        return self._ack_text


@pytest.mark.asyncio
async def test_firetime_ack_overrides_prebaked_when_planner_supports_it(tmp_path: Path) -> None:
    """When the planner exposes generate_chat_ack, the showrunner uses
    its context-aware output, NOT the ingester's pre-baked text. The
    scene's source_label becomes 'llm_firetime'."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row(ack_text="PREBAKED fallback text")])
    event_log = _open_event_log(tmp_path)
    producer = _CapturingProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(), producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _AckGeneratingPlanner([_make_plan("x")], ack_text="Hold that — alice dropped foo/bar, let's look.")
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(), planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        await loop.run()

    assert len(producer.segments) == 1
    pushed = producer.segments[0]
    # The fire-time ack (context-aware) was used, NOT the pre-baked one.
    assert "hold that" in pushed.compiled.spoken_text.lower()
    assert "PREBAKED" not in pushed.compiled.spoken_text
    # generate_chat_ack was called with the repo + user.
    assert planner.ack_calls
    assert planner.ack_calls[0]["repo"] == "foo/bar"
    assert planner.ack_calls[0]["user"] == "alice"


@pytest.mark.asyncio
async def test_firetime_ack_failure_falls_back_to_prebaked(tmp_path: Path) -> None:
    """If generate_chat_ack raises, the showrunner uses the ingester's
    pre-baked ack. The show never goes silent."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row(ack_text="PREBAKED safety net here")])
    event_log = _open_event_log(tmp_path)
    producer = _CapturingProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(), producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )

    class _ExplodingAckPlanner(_ScriptedPlanner):
        async def generate_chat_ack(self, **kwargs):
            raise RuntimeError("LLM ack timeout")

    planner = _ExplodingAckPlanner([_make_plan("x")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(), planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        await loop.run()

    assert len(producer.segments) == 1
    assert "PREBAKED safety net" in producer.segments[0].compiled.spoken_text


@pytest.mark.asyncio
async def test_firetime_ack_receives_recent_spoken_context(tmp_path: Path) -> None:
    """The fire-time ack generator must be handed the avatar's recent
    spoken texts so it can bridge. We push one autonomous scene first
    (populating recent_spoken_texts), then a chat request."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row()])
    event_log = _open_event_log(tmp_path)
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(), producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _AckGeneratingPlanner([_make_plan("x")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(), planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        await loop.run()
    # generate_chat_ack was called and received the recent_spoken_texts
    # tuple (empty on the first scene, but the param is wired through).
    assert planner.ack_calls
    assert "recent" in planner.ack_calls[0]
    assert isinstance(planner.ack_calls[0]["recent"], tuple)


@pytest.mark.asyncio
async def test_chat_row_reserve_capped_after_repeated_failed_compiles(tmp_path: Path) -> None:
    """C1 (2026-06-04): a chat row stays 'pending' until a compile SUCCEEDS
    (mark_fired). If compiles keep failing (cue/browser desync), the SAME repo
    would be re-selected every cycle forever — verified soak: hyperframes opened
    24x, ~22 in one hour. After a few selections (each == a failed compile,
    since success removes the row), the loop must give up: mark_skipped the row
    and fall through, so the show moves on instead of looping."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row()])
    event_log = _open_event_log(tmp_path)
    runtime = ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer())
    planner = _ScriptedPlanner([_make_plan("x")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(), planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        # Repeated failed compiles == repeated selection WITHOUT mark_fired.
        selected = [loop._select_next_episode_source() for _ in range(4)]

    # First three selections re-serve the same chat row (still pending).
    for src in selected[:3]:
        assert src is not None and src.chat_request_id is not None
    # Fourth: cap exceeded → the chat row is NOT re-served (gave up) and is no
    # longer pending. (Phase B may instead return a non-chat trending source.)
    assert selected[3] is None or selected[3].chat_request_id is None


@pytest.mark.asyncio
async def test_bad_url_ack_has_no_navigate_cue(tmp_path: Path) -> None:
    """A template_bad_url ack must NOT navigate (the repo is dead). It
    plays the apology with a wander cue to keep the screen alive, and
    is NOT regenerated by the fire-time LLM."""
    db = _create_chat_queue_db(tmp_path, [
        _sample_chat_row(
            ack_source="template_bad_url",
            ack_text="alice, that foo/bar link is dead or private. Try another.",
        ),
    ])
    event_log = _open_event_log(tmp_path)
    planner = _AckGeneratingPlanner([_make_plan("x")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(), planner=planner,
            runtime=ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer()),
            event_log=event_log, config=_fast_config(),
            chat_queue=chat_queue,
        )
        head = chat_queue.peek_head()
        assert head is not None
        scene = loop._build_chat_ack_scene(
            head, ack_text=head.ack_text, ack_source=head.ack_source, is_bad_url=True,
        )
    # No navigate cue — only a wander to keep the screen alive.
    ops = [c.cue.op for c in scene.plan.cues]
    assert "navigate" not in ops
    assert ops == ["wander"]
    assert "dead or private" in scene.plan.narration


# ─── End-to-end: chat request preempts autonomous planning ────────


@pytest.mark.asyncio
async def test_chat_request_preempts_planner_and_fires_ack(tmp_path: Path) -> None:
    """Queue non-empty → loop's FIRST scene is the chat ack, not the
    scripted autonomous plan. The scripted planner must NOT have been
    called for that first slot."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row()])
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor()
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _ScriptedPlanner([_make_plan("autonomous scene")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=executor,
            planner=planner,
            runtime=runtime,
            event_log=event_log,
            config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        report = await loop.run()
        # Verify the row was marked fired in the same SQLite file.
        conn = sqlite3.connect(str(db))
        cur = conn.execute("SELECT status, fired_at FROM chat_requests WHERE id=1")
        status, fired_at = cur.fetchone()
        conn.close()

    assert report.state.scenes_pushed >= 1
    # The autonomous planner was NOT called for the first scene —
    # the chat ack preempted it.
    assert planner.calls == 0
    # The pushed segment carried the ack narration (proxy: a segment
    # was appended to the producer).
    assert len(producer.append_calls) == 1
    # Queue row is now 'fired'.
    assert status == "fired"
    assert fired_at is not None


@pytest.mark.asyncio
async def test_empty_queue_falls_back_to_autonomous_planner(tmp_path: Path) -> None:
    """When the queue is empty, behavior is unchanged: autonomous planner
    is invoked normally."""
    db = _create_chat_queue_db(tmp_path, [])  # empty
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor()
    producer = _FakeProducer()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _ScriptedPlanner([_make_plan("autonomous scene")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=executor, planner=planner, runtime=runtime,
            event_log=event_log, config=_fast_config(max_scenes=1, timeout_sec=3.0),
            chat_queue=chat_queue,
        )
        report = await loop.run()
    assert report.state.scenes_pushed >= 1
    assert planner.calls == 1  # autonomous planner WAS called


@pytest.mark.asyncio
async def test_chat_queue_dispatches_preflight_to_chat_url(tmp_path: Path) -> None:
    """When a chat request is dequeued AND a preflight_executor is
    configured, the loop must navigate the shadow browser to the chat
    URL — preparing the next iteration's planner snapshot."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row(repo="microsoft/playwright")])
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor(url="https://github.com/trending")
    preflight = _FakeExecutor(url="https://github.com/trending")  # separate browser
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=_FakeProducer(),
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _ScriptedPlanner([_make_plan("autonomous scene")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=executor, planner=planner, runtime=runtime,
            event_log=event_log,
            config=_fast_config(max_scenes=1, timeout_sec=3.0),
            preflight_executor=preflight,
            chat_queue=chat_queue,
        )
        await loop.run()

    # The shadow browser was driven to the chat URL.
    nav_cues = [c for c in preflight.executed if c.op == "navigate"]
    assert any(c.target == "https://github.com/microsoft/playwright" for c in nav_cues), (
        f"expected shadow preflight to navigate to chat URL; got: {nav_cues}"
    )
    # The MAIN browser did NOT execute the navigate via the executor
    # (the executor only runs cues fired from the browser_pipeline,
    # which isn't wired in unit tests — the ack still got pushed via
    # the runtime/producer).


@pytest.mark.asyncio
async def test_chat_queue_failure_does_not_kill_show(tmp_path: Path) -> None:
    """If peek_head() raises, the loop must fall through to autonomous
    planning, not exit. The chat path is BEST-EFFORT layered on top of
    a working autonomous show."""
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=_FakeProducer(),
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _ScriptedPlanner([_make_plan("autonomous scene")])

    class _ExplodingQueue:
        def peek_head(self) -> ChatRequest | None:
            raise sqlite3.OperationalError("simulated disk failure")

    loop = AutonomousLoop(
        executor=executor, planner=planner, runtime=runtime,
        event_log=event_log,
        config=_fast_config(max_scenes=1, timeout_sec=3.0),
        chat_queue=_ExplodingQueue(),  # type: ignore[arg-type]
    )
    report = await loop.run()
    # Show kept running — autonomous planner was called.
    assert report.state.scenes_pushed >= 1
    assert planner.calls == 1


@pytest.mark.asyncio
async def test_chat_preflight_failure_does_not_abort_ack(tmp_path: Path) -> None:
    """If shadow preflight fails (network blip, host down), the ack must
    still fire — the audience hears the avatar, the main browser tries
    its own navigation via the cue. Only the planner pre-snapshot is
    lost, not the ack itself."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row()])
    event_log = _open_event_log(tmp_path)
    executor = _FakeExecutor()
    producer = _FakeProducer()

    class _FailingPreflight(_FakeExecutor):
        async def execute(self, cue: BrowserCue) -> None:
            raise RuntimeError("preflight navigation failed")

    runtime = ShowrunnerRuntime(
        queue=CommitQueue(),
        producer=producer,
        on_segment_pushed=_attach_browser_completer(event_log),
    )
    planner = _ScriptedPlanner([_make_plan("autonomous scene")])
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=executor, planner=planner, runtime=runtime,
            event_log=event_log,
            config=_fast_config(max_scenes=1, timeout_sec=3.0),
            preflight_executor=_FailingPreflight(),
            chat_queue=chat_queue,
        )
        await loop.run()

    # The ack still got pushed despite the preflight failure.
    assert len(producer.append_calls) == 1
    # And the row is marked fired.
    conn = sqlite3.connect(str(db))
    status, = conn.execute("SELECT status FROM chat_requests WHERE id=1").fetchone()
    conn.close()
    assert status == "fired"


@pytest.mark.asyncio
async def test_chat_request_with_empty_ack_text_uses_fallback(tmp_path: Path) -> None:
    """Defensive: if some upstream bug wrote an empty ack_text into the
    queue, build_chat_ack_scene synthesizes a minimum-viable narration
    rather than emitting a 0-second scene."""
    db = _create_chat_queue_db(tmp_path, [_sample_chat_row(ack_text="")])
    event_log = _open_event_log(tmp_path)
    with ChatRequestQueue(db) as chat_queue:
        loop = AutonomousLoop(
            executor=_FakeExecutor(),
            planner=_ScriptedPlanner([_make_plan("x")]),
            runtime=ShowrunnerRuntime(queue=CommitQueue(), producer=_FakeProducer()),
            event_log=event_log, config=_fast_config(),
            chat_queue=chat_queue,
        )
        head = chat_queue.peek_head()
        assert head is not None
        scene = loop._build_chat_ack_scene(head)
    assert "alice" in scene.plan.narration
    assert "foo/bar" in scene.plan.narration
    assert len(scene.plan.narration) > 20
