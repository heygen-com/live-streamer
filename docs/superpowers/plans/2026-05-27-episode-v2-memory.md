# Episode v2 — Plan 6: Cross-Episode Memory

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty.

**Goal:** Stop the host repeating itself across repos. Keep a bounded history of finished episodes (repo, score, verdict line, beats, submitter) and feed a compact summary of recent episodes into the author's single call (`memory=`), so episode N+1 knows what episodes N..N-3 already said and picks fresh angles.

**Architecture:** A new lean `show_ledger.py` (`EpisodeSummary` + `ShowLedger`) holds an in-memory bounded deque of episode summaries with a `render()` that produces the author memory block. The loop owns one `ShowLedger`; in `_compile_next_episode` it (1) renders the ledger BEFORE producing → passes it as `memory=` through the producer to `author_episode`, and (2) records a new `EpisodeSummary` AFTER producing. The producer callable gains a `memory=` kwarg threaded to `produce_episode` → `author_episode` (which already builds the `memory` payload key, Plan 2).

**Tech Stack:** Python 3.12, `pytest`. Tests run from `showrunner/`.

**Depends on:** Plans 1–5. The author already accepts `memory: str` and embeds it in its user payload (`_build_author_payload`, Plan 2); this plan fills it with real content. Reactive mode is unaffected (the ledger is only touched inside `_compile_next_episode`).

**Why lean (not the archive's `ShowLedger` verbatim):** the archived ledger is coupled to v2-dropped types (`episode.BrowserState`, chunk-level `record_chunk`, the reactive `RepoRoastState` fold). v2 episodes are whole-repo single calls, so the cross-episode signal is the episode-summary list — this is a focused re-implementation, not a port.

**Out of scope (noted):** scout-driven *filler episodes* (Plan 5 left filler as the reactive path). The same `_select_next_episode_source` could later add a scout branch; not in this plan.

---

## File Structure

- **Create** `showrunner/showrunner/show_ledger.py` — `EpisodeSummary` + `ShowLedger`.
- **Modify** `showrunner/showrunner/autonomous_loop.py` — `self._show_ledger`; render memory + record summary in `_compile_next_episode`; pass `memory=` to the producer.
- **Modify** `showrunner/tools/run_autonomous_loop.py` — the producer inner callable accepts `memory=`.
- **Create** `showrunner/tests/test_show_ledger.py`.
- **Modify** `showrunner/tests/test_autonomous_loop_episode.py` — memory-threading + summary-recording tests.

---

## Task 1: `show_ledger.py`

**Files:**
- Create: `showrunner/showrunner/show_ledger.py`
- Test: `showrunner/tests/test_show_ledger.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_show_ledger.py`:

```python
from showrunner.show_ledger import EpisodeSummary, ShowLedger


def _summary(repo: str, score: int, line: str, beats=("claim", "verdict"), submitter=None) -> EpisodeSummary:
    return EpisodeSummary(repo=repo, score=score, verdict_line=line, beats=tuple(beats), submitter=submitter)


def test_record_and_recent_newest_first() -> None:
    ledger = ShowLedger()
    ledger.record(_summary("a/one", 30, "Needs receipts."))
    ledger.record(_summary("b/two", 70, "Ship it."))
    recent = ledger.recent(5)
    assert [s.repo for s in recent] == ["b/two", "a/one"]


def test_history_is_bounded() -> None:
    ledger = ShowLedger(max_history=3)
    for i in range(6):
        ledger.record(_summary(f"r/{i}", i * 10, f"line {i}"))
    recent = ledger.recent(10)
    assert len(recent) == 3
    assert [s.repo for s in recent] == ["r/5", "r/4", "r/3"]


def test_recent_caps_n() -> None:
    ledger = ShowLedger()
    for i in range(5):
        ledger.record(_summary(f"r/{i}", i, "x"))
    assert len(ledger.recent(2)) == 2


def test_render_empty_is_empty_string() -> None:
    assert ShowLedger().render() == ""


def test_render_includes_repo_score_verdict_and_submitter() -> None:
    ledger = ShowLedger()
    ledger.record(_summary("vercel/next.js", 28, "Investor Theater.", beats=("claim", "install", "verdict"), submitter="alex"))
    out = ledger.render()
    assert "vercel/next.js" in out
    assert "28" in out
    assert "Investor Theater." in out
    assert "alex" in out
    # the block is framed as an anti-repeat instruction
    assert "repeat" in out.lower() or "fresh" in out.lower()


def test_render_caps_to_n_most_recent() -> None:
    ledger = ShowLedger()
    for i in range(6):
        ledger.record(_summary(f"r/{i}", i, f"line {i}"))
    out = ledger.render(n=2)
    assert "r/5" in out and "r/4" in out
    assert "r/3" not in out
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_show_ledger.py -q`
Expected: FAIL — module not defined.

- [ ] **Step 3: Implement**

Create `showrunner/showrunner/show_ledger.py`:

```python
"""Lean cross-episode memory for the Episode v2 show.

An in-memory bounded history of finished episodes. `render()` produces the
compact memory block fed into the author's single call so the host doesn't
repeat critiques/phrasing across repos. No disk persistence (the show is a
continuous process); durable per-repo scoring lives in the verdict store
(Plan 7), which is a different concern.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class EpisodeSummary:
    """Compact record of one finished episode, fed to the next author call."""

    repo: str
    score: int
    verdict_line: str
    beats: tuple[str, ...] = ()
    submitter: str | None = None


@dataclass
class ShowLedger:
    max_history: int = 6
    _history: deque[EpisodeSummary] = field(default_factory=deque)

    def __post_init__(self) -> None:
        # Re-bound the deque to max_history (a frozen default_factory can't
        # carry the instance's max_history).
        self._history = deque(self._history, maxlen=max(1, self.max_history))

    def record(self, summary: EpisodeSummary) -> None:
        """Append a finished-episode summary (newest first, bounded)."""
        self._history.appendleft(summary)

    def recent(self, n: int = 4) -> list[EpisodeSummary]:
        """The n most-recent summaries, newest first."""
        n = max(0, int(n))
        return list(self._history)[:n]

    def render(self, n: int = 4) -> str:
        """The author memory block. Empty string when there's no history."""
        items = self.recent(n)
        if not items:
            return ""
        lines = [
            "Repos already roasted this session — do NOT reuse these critiques or phrasings; "
            "find fresh angles and don't re-rate them the same way by reflex:"
        ]
        for s in items:
            who = f" (submitted by @{s.submitter})" if s.submitter else " (house pick)"
            beats = f" [{'/'.join(s.beats)}]" if s.beats else ""
            lines.append(f"- {s.repo} -> {s.score}/100: {s.verdict_line}{who}{beats}")
        return "\n".join(lines)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_show_ledger.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 2: Thread memory through the producer + record summaries

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`__init__`, `_compile_next_episode`)
- Modify: `showrunner/tools/run_autonomous_loop.py` (`_build_episode_producer` inner callable)
- Test: `showrunner/tests/test_autonomous_loop_episode.py`, `showrunner/tests/test_run_autonomous_loop_layout.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
from showrunner.show_ledger import ShowLedger


class _MemoryCapturingQueue:
    """Yields a sequence of chat heads, one per peek_head, popping on mark_fired."""

    def __init__(self, heads):
        self._heads = list(heads)
        self.fired = []
        self.skipped = []

    def peek_head(self):
        return self._heads[0] if self._heads else None

    def mark_fired(self, rid):
        self.fired.append(rid)
        if self._heads:
            self._heads.pop(0)

    def mark_skipped(self, rid, reason):
        self.skipped.append((rid, reason))
        if self._heads:
            self._heads.pop(0)


@pytest.mark.asyncio
async def test_memory_threads_into_producer_and_summary_recorded() -> None:
    seen_memory = []

    async def producer(url, *, memory=""):
        seen_memory.append(memory)
        # score/title differ per repo so we can see them in the next memory
        title = "react" if "react" in url else "vue"
        return ProducedEpisode(
            segments=_roast("claim", "verdict"),
            verdict=Verdict(score=(72 if title == "react" else 31), line=f"{title} verdict."),
            repo_url=url,
        )

    loop = _seeding_loop(producer=producer)
    loop._chat_queue = _MemoryCapturingQueue([
        _chat_req(repo="facebook/react", user="kev", rid=1),
        _chat_req(repo="vuejs/vue", user="sam", rid=2),
    ])
    loop._show_ledger = ShowLedger()

    # Episode 1 (react): drain its 3 scenes (ack + claim + verdict).
    for _ in range(3):
        await loop._next_episode_scene()
    # Episode 2 (vue): first scene triggers compile #2.
    await loop._next_episode_scene()

    # Episode 1 saw EMPTY memory; episode 2's memory mentions react + its score.
    assert seen_memory[0] == ""
    assert "facebook/react" in seen_memory[1]
    assert "72" in seen_memory[1]
    # both episodes fired
    assert loop._chat_queue.fired == [1, 2]


@pytest.mark.asyncio
async def test_ledger_records_repo_score_and_submitter() -> None:
    async def producer(url, *, memory=""):
        return ProducedEpisode(segments=_roast("claim", "verdict"), verdict=Verdict(score=44, line="Mid."), repo_url=url)

    loop = _seeding_loop(chat_head=_chat_req(repo="foo/bar", user="alex", rid=9), producer=producer)
    loop._show_ledger = ShowLedger()
    await loop._next_episode_scene()  # compiles episode 1

    recent = loop._show_ledger.recent(5)
    assert len(recent) == 1
    assert recent[0].repo == "foo/bar"
    assert recent[0].score == 44
    assert recent[0].submitter == "alex"
    assert "claim" in recent[0].beats and "verdict" in recent[0].beats
```

Add to `showrunner/tests/test_run_autonomous_loop_layout.py`:

```python
import pytest


@pytest.mark.asyncio
async def test_episode_producer_forwards_memory(monkeypatch):
    captured = {}

    async def fake_produce(url, *, hidden_executor, client, memory=""):
        captured["url"] = url
        captured["memory"] = memory
        return "PRODUCED"

    import showrunner.episode_pipeline as ep
    monkeypatch.setattr(ep, "produce_episode", fake_produce)

    prod = run_autonomous_loop._build_episode_producer(preflight_executor=object(), client=object())
    result = await prod("https://github.com/foo/bar", memory="prev: x/y 22/100")
    assert result == "PRODUCED"
    assert captured["memory"] == "prev: x/y 22/100"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py tests/test_run_autonomous_loop_layout.py -q`
Expected: FAIL — `_show_ledger` not set; producer/`_compile_next_episode` don't pass/record memory.

- [ ] **Step 3: Implement**

In `autonomous_loop.py` `__init__`, add the ledger next to the episode state:

```python
        self._episode_submitter: str | None = None
        from .show_ledger import ShowLedger
        self._show_ledger = ShowLedger()
```

(Top-level import preferred: add `from .show_ledger import ShowLedger` with the other imports and just `self._show_ledger = ShowLedger()` here.)

Update `_compile_next_episode` (the good-repo branch from Plan 5) to render memory before producing and record a summary after:

```python
        # Good repo: capture + author + ground (1 LLM call), with cross-episode
        # memory so the host doesn't repeat itself.
        memory = self._show_ledger.render()
        try:
            produced = await self._episode_producer(source.url, memory=memory)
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
        # Record the episode so the NEXT author call sees it (anti-repeat).
        if self._episode_verdict is not None:
            from .show_ledger import EpisodeSummary
            self._show_ledger.record(
                EpisodeSummary(
                    repo=_repo_slug_from_url(source.url),
                    score=int(getattr(self._episode_verdict, "score", 0)),
                    verdict_line=str(getattr(self._episode_verdict, "line", "")),
                    beats=tuple(seg.title for seg in roast),
                    submitter=source.submitter,
                )
            )
        logger.info(
            "autonomous_loop.episode_compiled url=%s submitter=%s scenes=%s verdict=%s",
            source.url, source.submitter, len(scenes), getattr(self._episode_verdict, "score", None),
        )
        self._emit_debug("episode_compiled", {"url": source.url, "submitter": source.submitter, "scenes": len(scenes)})
```

Add the small helper (module scope, near the other URL helpers):

```python
def _repo_slug_from_url(url: str) -> str:
    """Best-effort 'owner/name' from a github repo URL; falls back to the URL."""
    try:
        from urllib.parse import urlparse

        parts = [p for p in urlparse(url).path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    except Exception:  # noqa: BLE001
        pass
    return url
```

In `run_autonomous_loop.py`, update the producer inner callable to accept + forward `memory`:

```python
    async def _producer(url: str, *, memory: str = ""):
        from showrunner.episode_pipeline import produce_episode

        return await produce_episode(url, hidden_executor=preflight_executor, client=client, memory=memory)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_autonomous_loop_episode.py tests/test_run_autonomous_loop_layout.py -q`
Expected: PASS.

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report files changed, the green summary line, and confirm reactive mode is unchanged (the ledger lives only inside `_compile_next_episode`). Note that whether the memory block actually changes the LLM's behavior (less repetition) needs a live multi-repo soak to judge.

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements Component 7 (memory) — bounded episode-summary history fed into the author so cross-repo repetition is suppressed; submitter threaded into the summary (sets up Plan 7 attribution). Lean v2 ledger (no dropped `BrowserState`/chunk coupling).
- **Placeholder scan:** none — full code in every step.
- **Type consistency:** `EpisodeSummary(repo, score, verdict_line, beats, submitter)` and `ShowLedger.record/recent/render` are stable across both tests and the loop call. `_compile_next_episode` builds memory (str) before the producer and records after; the producer signature is now `(url, *, memory="")` consistently in the runner, `produce_episode` (already had `memory=""`, Plan 4), and `author_episode` (already had `memory=""`, Plan 2).
- **Reactive safety:** the ledger + memory are only referenced inside `_compile_next_episode` (episode-mode-only). `produce_episode`/`author_episode` already accepted `memory`. No reactive change.
- **Known limitations (honest):** (1) memory is in-memory only (dies on restart) — durable per-repo scoring is Plan 7's `verdicts.sqlite`, a separate concern. (2) `EpisodeSummary` is recorded at compile time (we have repo+verdict+beats then), not at episode-completion — fine for anti-repeat, but it records even if the episode is later cut short by URL divergence. (3) Effectiveness (does the host actually vary?) needs a live multi-repo soak.

---

## Next

Plan 7 — **Verdict persistence + leaderboard tests**: a `repo_scores` writer (schema pinned by the already-built leaderboard reader: `id` autoincrement, `repo`, `score`, `submitter`) writing `verdicts.sqlite` on episode completion using `_episode_verdict` + `_episode_submitter`; spoken-on-reveal number ties to the stored number; **add the missing `_read_leaderboard_overlay` + `leaderboard.html` tests** from the overlay review; duplicate-repo callback (optional). That closes the v2 build.

## Execution Handoff

Plan 6 complete and saved. Options:
1. **Subagent-driven** (recommended) — fresh subagent per task, review between.
2. **Inline** — run Tasks 1–2 here with checkpoints.
3. **Write Plan 7 (verdict persistence — the last plan) next**.

Either build path: report-only, no commits.
