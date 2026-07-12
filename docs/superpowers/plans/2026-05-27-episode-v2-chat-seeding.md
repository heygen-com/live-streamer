# Episode v2 — Plan 5: Chat-Queue Wiring + Chat-First Seeding

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty.

**Goal:** Make viewer-submitted repos drive the show (the #1 product goal). Two missing pieces: (1) **wire `ChatRequestQueue` + the episode producer into the runner** so the loop actually receives them; (2) **chat-first episode seeding** in the loop — at each episode boundary, dequeue a chat repo (priority), prepend the submitter ack scene that navigates to it, `mark_fired`, capture+author+ground the repo into a full episode, and thread the submitter through for the verdict. When the chat queue is empty, fall through to the existing reactive autonomous show (scout-driven) as filler.

**Scope (post-review narrowing):** The chat/leaderboard OBS overlays + server endpoints are **already implemented** in the working tree (reviewed, fail-safe, XSS-safe) — this plan does NOT touch them. v1 filler = the reactive path (chat repos get the dense episode treatment; between submissions the normal reactive show runs). Scout-driven *filler episodes* are a later enhancement (noted in Plan 6).

**Architecture:** The runner constructs a `ChatRequestQueue` (when `--chat-queue-db` is set) and an `episode_producer` (a partial over `produce_episode` bound to the hidden preflight executor + the LLM client), passing both into `AutonomousLoop` along with `episode_mode`/`episode_seed_url`. In the loop, `_compile_next_episode` (from Plan 4) is reworked: it asks `_select_next_episode_source()` for the next repo (chat `peek_head()` first → else the one-time seed → else `None` → reactive), builds the navigating ack scene for chat repos, prepends it, produces the roast scenes, and marks the chat row fired. The reactive per-scene chat preemption (`_maybe_dequeue_chat_request`) is gated OFF in episode mode so chat is handled exactly once.

**Tech Stack:** Python 3.12, `pytest` + `pytest-asyncio`. Tests run from `showrunner/`.

**Depends on:** Plans 1–4 (`capture_repo`, `author_episode`, `ground_episode`, `produce_episode`/`ProducedEpisode`, the loop's episode scene source). The chat reader (`chat_request_queue.py`), `_build_chat_ack_scene`, and `chat_ingester/` already exist. Reactive mode (`episode_mode=False` or no `episode_producer`) is unchanged.

---

## File Structure

- **Modify** `showrunner/tools/run_autonomous_loop.py` — `--episode-mode` / `--episode-seed-url` / `--chat-queue-db` flags; `_resolve_chat_queue_db` + `_build_episode_producer` helpers; construct `ChatRequestQueue` + producer; pass them + episode config to `AutonomousLoop`; close the queue + episode client on shutdown.
- **Modify** `showrunner/showrunner/autonomous_loop.py` — `_EpisodeSource` dataclass; `_select_next_episode_source`; rework `_compile_next_episode`; `_episode_submitter` state; gate reactive chat off in episode mode.
- **Modify** `showrunner/tests/test_run_autonomous_loop_layout.py` — new flags + helper tests.
- **Modify** `showrunner/tests/test_autonomous_loop_episode.py` — chat-seeding tests.

---

## Task 1: Runner — flags, helpers, and wiring

**Files:**
- Modify: `showrunner/tools/run_autonomous_loop.py`
- Test: `showrunner/tests/test_run_autonomous_loop_layout.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_run_autonomous_loop_layout.py`:

```python
def test_episode_flags_parse(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_EPISODE_MODE", raising=False)
    monkeypatch.delenv("SHOWRUNNER_EPISODE_SEED_URL", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--episode-seed-url", "https://github.com/foo/bar",
    ])
    assert args.episode_mode is True
    assert args.episode_seed_url == "https://github.com/foo/bar"


def test_episode_mode_defaults_off(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_EPISODE_MODE", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert args.episode_mode is False
    assert args.episode_seed_url == ""


def test_resolve_chat_queue_db_prefers_flag_over_env(monkeypatch):
    monkeypatch.setenv("CHAT_QUEUE_DB", "/from/env.sqlite")
    args = run_autonomous_loop._parser().parse_args(["--chat-queue-db", "/from/cli.sqlite"])
    assert run_autonomous_loop._resolve_chat_queue_db(args) == "/from/cli.sqlite"


def test_resolve_chat_queue_db_empty_when_unset(monkeypatch):
    monkeypatch.delenv("CHAT_QUEUE_DB", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    assert run_autonomous_loop._resolve_chat_queue_db(args) == ""


def test_build_episode_producer_none_without_preflight():
    assert run_autonomous_loop._build_episode_producer(preflight_executor=None, client=object()) is None


def test_build_episode_producer_none_without_client():
    assert run_autonomous_loop._build_episode_producer(preflight_executor=object(), client=None) is None


def test_build_episode_producer_returns_callable():
    prod = run_autonomous_loop._build_episode_producer(preflight_executor=object(), client=object())
    assert callable(prod)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_run_autonomous_loop_layout.py -q`
Expected: FAIL — flags/helpers not defined.

- [ ] **Step 3: Implement**

In `_parser()` (near the other flags), add:

```python
    parser.add_argument(
        "--episode-mode",
        action="store_true",
        default=os.environ.get("SHOWRUNNER_EPISODE_MODE", "").lower() in ("1", "true", "yes"),
        help="Drive the show with the storyboard episode engine (capture -> 1 author call -> grounded cues), "
             "falling back to the reactive planner on failure/empty. Requires --real-llm and shadow_preflight.",
    )
    parser.add_argument(
        "--episode-seed-url",
        default=os.environ.get("SHOWRUNNER_EPISODE_SEED_URL", ""),
        help="A single repo URL the episode engine roasts when the chat queue is empty (v1 filler seed).",
    )
    parser.add_argument(
        "--chat-queue-db",
        default=os.environ.get("CHAT_QUEUE_DB", ""),
        help="Path to the chat_ingester SQLite queue. When set, viewer-submitted repos drive the show.",
    )
```

Add the helpers near the other module-level resolvers:

```python
def _resolve_chat_queue_db(args) -> str:
    """The chat queue DB path: CLI flag wins over CHAT_QUEUE_DB env (the
    parser default already folds the env in). Empty string = no chat."""
    return (args.chat_queue_db or "").strip()


def _build_episode_producer(*, preflight_executor, client):
    """Bind `produce_episode` to the hidden executor + LLM client, or return
    None when episode production isn't possible (no hidden browser to capture
    with, or no client). None makes the loop run reactive even if --episode-mode
    is set."""
    if preflight_executor is None or client is None:
        return None

    async def _producer(url: str):
        from showrunner.episode_pipeline import produce_episode

        return await produce_episode(url, hidden_executor=preflight_executor, client=client, memory="")

    return _producer
```

In the construction block, build the episode client + chat queue + producer (after the `planner` is built, before `AutonomousLoop(...)`):

```python
            # Episode v2 collaborators. Episode production needs a real LLM
            # client (to author) and a hidden browser (to capture). When
            # either is missing, the producer is None and the loop runs
            # reactive even under --episode-mode.
            episode_client = None
            if args.episode_mode and args.real_llm:
                # CRITICAL — TWO defaults must be bumped for the episode author,
                # both live-verified the hard way:
                # 1. max_tokens: reactive scenes need ~900; an episode (5-7 scenes
                #    + cue_intents + verdict in one JSON) is 3-5k tokens. With 900
                #    the response truncates mid-string → "Unterminated string"
                #    parse error → silent reactive fallback on every repo.
                # 2. timeout_sec: at ~50 tok/sec Sonnet, a 3-5k-token response
                #    takes 60-100s. The reactive 30s timeout fires mid-stream →
                #    APITimeoutError (live: 92s = 3× 30s retries). Bump timeout
                #    AND set max_retries=0 — retrying a long timeout just burns
                #    more seconds with no real chance of success; the reactive
                #    fallback is right there.
                _author_inner = AnthropicSceneClient.from_env()
                _author_inner.max_tokens = int(os.environ.get("SHOWRUNNER_EPISODE_MAX_TOKENS", "8000"))
                _author_inner.timeout_sec = float(os.environ.get("SHOWRUNNER_EPISODE_TIMEOUT_SEC", "120"))
                _author_inner.max_retries = int(os.environ.get("SHOWRUNNER_EPISODE_MAX_RETRIES", "0"))
                episode_client = DebugSceneClient(inner=_author_inner, sink=debug_sink)
            episode_producer = _build_episode_producer(
                preflight_executor=preflight_executor, client=episode_client,
            )

            chat_db = _resolve_chat_queue_db(args)
            chat_queue = None
            if chat_db:
                from showrunner.chat_request_queue import ChatRequestQueue

                chat_queue = ChatRequestQueue(chat_db)
                chat_queue.open()
```

Pass them into `AutonomousLoop(...)` (add the kwargs) and add the two config fields:

```python
                    loop = AutonomousLoop(
                        executor=executor,
                        preflight_executor=preflight_executor,
                        planner=planner,
                        runtime=runtime,
                        event_log=event_log,
                        chat_queue=chat_queue,
                        episode_producer=episode_producer,
                        config=AutonomousLoopConfig(
                            ...  # existing fields unchanged
                            scout_navigation_mode=args.scout_navigation_mode,
                            locked_hosts=locked_hosts,
                            episode_mode=args.episode_mode,
                            episode_seed_url=args.episode_seed_url,
                        ),
                        on_debug_event=lambda kind, payload: debug_sink.post_nowait(kind, payload),
                    )
```

In the `finally:` block (after `planner.aclose()`), close the new resources:

```python
            finally:
                await planner.aclose()
                if episode_client is not None:
                    await episode_client.aclose()
                if chat_queue is not None:
                    chat_queue.close()
                if preflight_executor is not None:
                    await preflight_executor.aclose()
                ...  # rest unchanged
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_run_autonomous_loop_layout.py -q`
Expected: PASS. Then `cd showrunner && uv run pytest -q` stays green.

- [ ] **Step 5: Report.** Note: the `AutonomousLoop` construction edits are integration (not unit-tested by the layout suite); they need a live `--episode-mode --real-llm --chat-queue-db ...` smoke before stream.

---

## Task 2: Loop — chat-first episode seeding

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py`
- Test: `showrunner/tests/test_autonomous_loop_episode.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
from showrunner.chat_request_queue import ChatRequest
from showrunner.episode_pipeline import ProducedEpisode
from showrunner.episode_author import Verdict


class FakeChatQueue:
    def __init__(self, head=None):
        self._head = head
        self.fired = []
        self.skipped = []

    def peek_head(self):
        return self._head

    def mark_fired(self, rid):
        self.fired.append(rid)
        self._head = None

    def mark_skipped(self, rid, reason):
        self.skipped.append((rid, reason))
        self._head = None


def _chat_req(repo="vercel/next.js", user="alex", source="template", rid=7) -> ChatRequest:
    return ChatRequest(
        id=rid, twitch_user=user, twitch_msg_id="m1",
        github_url=f"https://github.com/{repo}", github_repo=repo,
        ack_text=f"{user} dropped {repo}. Let's see what it claims.", ack_source=source,
    )


def _seeding_loop(*, chat_head=None, producer=None, seed=""):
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
    loop._safe_visible_url = lambda: loop._episode_repo_url or "https://x"
    return loop


def _roast(*titles):
    return [SegmentPlan(title=t, narration=f"{t} narration long enough to count here.", cues=(), source="episode") for t in titles]


@pytest.mark.asyncio
async def test_chat_repo_becomes_episode_with_ack_first_and_submitter() -> None:
    produced_for = {}

    async def producer(url):
        produced_for["url"] = url
        return ProducedEpisode(segments=_roast("claim", "verdict"), verdict=Verdict(score=28, line="x"), repo_url=url)

    loop = _seeding_loop(chat_head=_chat_req(), producer=producer)

    first = await loop._next_episode_scene()   # triggers compile
    # the FIRST scene is the chat-ack (names the submitter, navigates to the repo)
    assert first.plan.source == "chat_ack"
    assert any(c.cue.op == "navigate" for c in first.plan.cues)
    assert "alex" in first.plan.narration
    # the producer captured the chat repo
    assert produced_for["url"] == "https://github.com/vercel/next.js"
    # submitter + verdict threaded for Plan 7
    assert loop._episode_submitter == "alex"
    assert loop._episode_verdict.score == 28
    # then the roast scenes follow, in order
    assert (await loop._next_episode_scene()).plan.title == "claim"
    assert (await loop._next_episode_scene()).plan.title == "verdict"
    # chat row marked fired
    assert loop._chat_queue.fired == [7]


@pytest.mark.asyncio
async def test_bad_chat_url_queues_apology_and_marks_skipped() -> None:
    async def producer(url):  # should NOT be called for a bad url
        raise AssertionError("producer must not run for a bad url")

    loop = _seeding_loop(chat_head=_chat_req(source="template_bad_url"), producer=producer)
    scene = await loop._next_episode_scene()
    assert scene.plan.source in ("template_bad_url", "chat_ack")
    # apology has NO navigate cue (the repo is dead)
    assert all(c.cue.op != "navigate" for c in scene.plan.cues)
    assert loop._chat_queue.skipped and loop._chat_queue.skipped[0][0] == 7
    assert loop._chat_queue.fired == []


@pytest.mark.asyncio
async def test_empty_chat_queue_falls_back_to_reactive() -> None:
    async def producer(url):
        raise AssertionError("no chat, no seed -> no production")

    loop = _seeding_loop(chat_head=None, producer=producer, seed="")
    assert await loop._next_episode_scene() is None  # -> reactive


@pytest.mark.asyncio
async def test_seed_used_when_chat_empty() -> None:
    async def producer(url):
        assert url == "https://github.com/seed/repo"
        return ProducedEpisode(segments=_roast("claim"), verdict=Verdict(score=15, line="x"), repo_url=url)

    loop = _seeding_loop(chat_head=None, producer=producer, seed="https://github.com/seed/repo")
    first = await loop._next_episode_scene()
    assert first.plan.title == "claim"   # seed episode, no ack (browser already there)
    assert loop._episode_submitter is None
```

Also add a guard test (reactive chat-preemption skipped in episode mode):

```python
@pytest.mark.asyncio
async def test_planner_worker_skips_reactive_chat_dequeue_in_episode_mode() -> None:
    # We assert the gating predicate the worker uses, not the whole worker:
    # in episode mode the reactive _maybe_dequeue_chat_request must not run.
    loop = _seeding_loop(chat_head=_chat_req(), producer=None)
    assert loop._reactive_chat_enabled() is False
    loop._config = AutonomousLoopConfig(episode_mode=False)
    assert loop._reactive_chat_enabled() is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: FAIL — `_select_next_episode_source` / `_episode_submitter` / `_reactive_chat_enabled` not defined; `_compile_next_episode` doesn't consult chat.

- [ ] **Step 3: Implement**

Add `_episode_submitter` to `__init__` (next to the other episode state from Plan 4):

```python
        self._episode_verdict = None
        self._episode_submitter: str | None = None
```

Add a small source dataclass at module scope (near the other private dataclasses):

```python
@dataclass(frozen=True)
class _EpisodeSource:
    url: str
    submitter: str | None
    chat_request_id: int | None
    nav_scene: "ScenePlannerResult | None"
    bad_url: bool = False
```

Add the gating predicate + source selection + the reworked compile:

```python
    def _reactive_chat_enabled(self) -> bool:
        """Reactive per-scene chat preemption runs only OUTSIDE episode mode.
        In episode mode the episode seeding owns chat (so a chat repo is
        handled exactly once, as a full episode)."""
        return not self._config.episode_mode

    def _select_next_episode_source(self) -> "_EpisodeSource | None":
        """Pick the next repo to roast: chat queue first, then the one-time
        seed, else None (-> reactive filler)."""
        if self._chat_queue is not None:
            try:
                head = self._chat_queue.peek_head()
            except Exception as e:  # noqa: BLE001 - chat must never crash the loop
                logger.warning("autonomous_loop.episode_chat_peek_failed error=%s", str(e)[:160])
                head = None
            if head is not None:
                is_bad = head.ack_source == "template_bad_url"
                ack = self._build_chat_ack_scene(head, is_bad_url=is_bad)
                return _EpisodeSource(
                    url="" if is_bad else head.github_url,
                    submitter=head.twitch_user,
                    chat_request_id=head.id,
                    nav_scene=ack,
                    bad_url=is_bad,
                )
        if not self._episode_seeded and self._config.episode_seed_url:
            self._episode_seeded = True
            return _EpisodeSource(
                url=self._config.episode_seed_url, submitter=None,
                chat_request_id=None, nav_scene=None,
            )
        return None

    async def _compile_next_episode(self) -> None:
        """Produce one episode (chat repo first, else seed) and load its scenes.
        Never raises — failures leave the queue empty so the caller falls back
        to reactive."""
        source = self._select_next_episode_source()
        if source is None:
            return
        nav_plan = source.nav_scene.plan if source.nav_scene is not None else None

        # Bad chat URL: queue just the apology (no navigate, no roast), skip it.
        if source.bad_url:
            if nav_plan is not None:
                self._episode_scenes.append(nav_plan)
            self._episode_repo_url = ""  # reactive resumes after the apology
            if source.chat_request_id is not None and self._chat_queue is not None:
                try:
                    self._chat_queue.mark_skipped(source.chat_request_id, "bad_url")
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.episode_mark_skipped_failed error=%s", str(e)[:160])
            return

        # Good repo: capture + author + ground (1 LLM call).
        try:
            produced = await self._episode_producer(source.url)
        except Exception as e:  # noqa: BLE001
            logger.warning("autonomous_loop.episode_produce_failed url=%s error=%s", source.url, str(e)[:160])
            self._emit_debug("episode_produce_failed", {"url": source.url, "error": str(e)[:160]})
            produced = None
        roast = list(getattr(produced, "segments", []) or []) if produced is not None else []
        scenes = ([nav_plan] if nav_plan is not None else []) + roast
        if not scenes:
            logger.info("autonomous_loop.episode_empty url=%s", source.url)
            return
        self._episode_repo_url = source.url
        self._episode_submitter = source.submitter
        self._episode_verdict = getattr(produced, "verdict", None)
        self._episode_scenes.extend(scenes)
        if source.chat_request_id is not None and self._chat_queue is not None:
            try:
                self._chat_queue.mark_fired(source.chat_request_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("autonomous_loop.episode_mark_fired_failed error=%s", str(e)[:160])
        logger.info(
            "autonomous_loop.episode_compiled url=%s submitter=%s scenes=%s verdict=%s",
            source.url, source.submitter, len(scenes), getattr(self._episode_verdict, "score", None),
        )
        self._emit_debug("episode_compiled", {"url": source.url, "submitter": source.submitter, "scenes": len(scenes)})
```

(Delete Plan 4's simpler `_next_episode_url` / old `_compile_next_episode` body — this supersedes them. `_next_episode_scene` and `_wrap_episode_scene` from Plan 4 are unchanged.)

Finally, gate the reactive chat preemption in `_planner_worker` (the `chat_scene = await self._maybe_dequeue_chat_request()` block, ~line 395):

```python
            chat_scene = await self._maybe_dequeue_chat_request() if self._reactive_chat_enabled() else None
            if chat_scene is not None:
                ...  # unchanged
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py -q`
Expected: PASS (all chat-seeding tests, plus the Plan 4 episode tests still green).

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report files changed, the green summary line, and confirm reactive mode (`episode_mode=False`) is unchanged (the reactive chat path still runs when `_reactive_chat_enabled()` is True; the episode methods are never reached). Note the runner wiring + the full chat→episode loop need a live `--episode-mode --real-llm --chat-queue-db state/chat_queue.sqlite` smoke (with the ingester running) before stream.

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements Requirement 0 / Component 6 — chat queue priority (`peek_head` first), submitter ack scene that navigates, `mark_fired` on episode start, submitter threaded (`_episode_submitter`) for the verdict (Plan 7), bad-URL apology + `mark_skipped`, scout/reactive as filler. Runner now actually passes `chat_queue` + `episode_producer` into the loop (the gap the audit found on both branches).
- **Placeholder scan:** none — full code in every step.
- **Type consistency:** `_select_next_episode_source -> _EpisodeSource | None`; `_compile_next_episode` reads `ProducedEpisode.segments`/`.verdict` defensively; `_build_chat_ack_scene` is the existing method (returns `ScenePlannerResult`, `.plan` is a `SegmentPlan` with `source` `chat_ack`/`template_bad_url`); `_next_episode_scene`/`_wrap_episode_scene` unchanged from Plan 4. `ChatRequest` fields match `chat_request_queue.py`.
- **Reactive safety:** `_reactive_chat_enabled()` keeps the reactive chat-boss behavior exactly when `episode_mode=False`; episode methods are only reachable under `episode_mode=True` + a non-None producer. The runner wires `chat_queue` only when `--chat-queue-db` is set (default off → no reactive behavior change).
- **Known limitations (honest):** (1) v1 filler is reactive, not scout-driven *episodes* (Plan 6 can add scout-filler episodes via the same `_select_next_episode_source`). (2) The chat-ack uses the ingester's pre-baked `ack_text` (no fire-time LLM ack regen in episode mode — 0 extra calls; the reactive path's `generate_chat_ack` could be added later). (3) The URL-divergence guard (Plan 4) + the ack-navigates-first timing rely on live cue resolution; needs a live smoke. (4) Runner construction edits are integration-tested only by the green suite + a manual smoke.

---

## Next

Plan 6 — **Memory**: port `show_ledger.py` (episode-summary history) from the archive; feed `RepoRoastState` coverage + recent episode summaries into `author_episode(... , memory=...)` so the host doesn't repeat itself across repos; optional scout-filler episodes. Plan 7 — **Verdict persistence**: a `repo_scores` writer (schema pinned by the already-built leaderboard reader: `id, repo, score, submitter`) writing `verdicts.sqlite` on episode completion with the threaded submitter; spoken-on-reveal number equals the stored number; **add the missing `_read_leaderboard_overlay` + `leaderboard.html` tests** flagged in the overlay review.

## Execution Handoff

Plan 5 complete and saved. Options:
1. **Subagent-driven** (recommended) — fresh subagent per task, review between.
2. **Inline** — run Tasks 1–2 here with checkpoints.
3. **Write Plan 6 (memory) next**.

Either build path: report-only, no commits.
