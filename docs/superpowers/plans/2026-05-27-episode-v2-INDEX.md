# Episode v2 — Plan Set Index & Execution Guide

**Master spec:** [`docs/superpowers/specs/2026-05-27-episode-v2-design-and-plan.md`](../specs/2026-05-27-episode-v2-design-and-plan.md) — read its "Post-audit verification & locked decisions" section first; it is the authoritative latest word (decisions, landmines, cherry-pick map).

This index lists every implementation plan, its dependencies, and **how to execute them** (what can run in parallel, what must be sequential, and what context a fresh Claude Code session needs).

---

## The seven plans

| # | Plan | Path | Goal (one line) |
|---|------|------|-----------------|
| 1 | Rich Capture | [`2026-05-27-episode-v2-rich-capture.md`](2026-05-27-episode-v2-rich-capture.md) | One hidden-browser snapshot → `EvidenceBundle` (clean README + document-ordered outline + anchors). |
| 2 | Episode Author | [`2026-05-27-episode-v2-author.md`](2026-05-27-episode-v2-author.md) | One LLM call → ordered scenes + cue-intents + hidden verdict; `SHOW_VOICE` + calibration ladder. |
| 3 | Grounder | [`2026-05-27-episode-v2-grounder.md`](2026-05-27-episode-v2-grounder.md) | Deterministic cue-intents → dense cues (point-first auto-scroll); `point` self-scroll; fixes 3 director tests. |
| 4 | Runtime Wiring | [`2026-05-27-episode-v2-runtime-wiring.md`](2026-05-27-episode-v2-runtime-wiring.md) | `produce_episode` + loop episode scene source behind `episode_mode`; `CommitQueue.discard`; reactive fallback. |
| 5 | Chat Wiring + Seeding | [`2026-05-27-episode-v2-chat-seeding.md`](2026-05-27-episode-v2-chat-seeding.md) | Wire `ChatRequestQueue` into the runner; chat-first → seed → reactive seeding; submitter threading. |
| 6 | Cross-Episode Memory | [`2026-05-27-episode-v2-memory.md`](2026-05-27-episode-v2-memory.md) | `ShowLedger` episode-summary history fed into the author so the host doesn't repeat across repos. |
| 7 | Verdict Persistence + Tests | [`2026-05-27-episode-v2-verdict-persistence.md`](2026-05-27-episode-v2-verdict-persistence.md) | `VerdictStore` → durable `repo_scores`; persist on finale; the missing leaderboard tests. |

---

## What each plan creates vs modifies (the dependency truth)

| # | Creates (new files) | Modifies (shared files) | Hard deps |
|---|---------------------|--------------------------|-----------|
| 1 | `episode_capture.py` | `browser_executor.py` (add `snapshot(*, limits=)`) | — |
| 2 | `episode_author.py`, `show_voice.py` | — | **1** (imports `EvidenceBundle`) |
| 3 | `episode_grounder.py` | `browser_executor.py` (`point_autoscroll`), `browser_director.py` (click-rule fix) | **1, 2** (imports `EvidenceBundle`/`OutlineEntry`, `CueIntent`/`Scene`/`EpisodePlan`) |
| 4 | `episode_pipeline.py` | `autonomous_loop.py`, `commit_queue.py` (`discard`) | **1, 2, 3** (`produce_episode` chains all three) |
| 5 | — | `autonomous_loop.py`, `run_autonomous_loop.py` | **4** (reworks `_compile_next_episode`, uses `ProducedEpisode`) |
| 6 | `show_ledger.py` | `autonomous_loop.py`, `run_autonomous_loop.py` | **5** (reworks the Plan-5 `_compile_next_episode`; producer `memory=`) |
| 7 | `verdict_store.py` | `autonomous_loop.py`, `run_autonomous_loop.py` | **4–6** (persist hook in `_next_episode_scene`; reads `_episode_verdict`/`_episode_submitter`) |

---

## Sequential or parallel?

**Verdict: build them in order (1 → 2 → 3 → 4 → 5 → 6 → 7). They are NOT safely parallelizable as written.** Two reasons:

1. **Import chain (1→2→3→4):** Plan 2's code/tests import Plan 1's `EvidenceBundle`; Plan 3 imports Plans 1+2; Plan 4's `produce_episode` chains all three. A later plan literally won't import/test without the earlier module present.
2. **Shared-file edits (4→5→6→7):** Plans 4, 5, 6, 7 **all edit `autonomous_loop.py`** — and they repeatedly rework the SAME methods (`__init__`, `_compile_next_episode`, `_next_episode_scene`). Plans 5, 6, 7 also all edit `run_autonomous_loop.py`. Running these in separate sessions = guaranteed merge conflicts on the same methods, plus each needs the prior's version present to build on.

### What CAN be done independently (marginal benefit)

Three pieces are **standalone new files with zero engine dependency** — a fresh session could build any of them at any time, even before Plan 1:

- `show_ledger.py` + `test_show_ledger.py` (Plan 6, **Task 1 only**).
- `verdict_store.py` + `test_verdict_store.py` (Plan 7, **Task 1 only**).
- The leaderboard tests `stream_orchestrator/tests/test_leaderboard_overlay.py` (Plan 7, **Task 3** — the reader already exists).

But their **wiring** (Plan 6 Task 2, Plan 7 Task 2) still must happen in sequence on `autonomous_loop.py`. So pre-building them saves little and adds coordination overhead. **Recommendation: don't bother parallelizing — just go 1→7.**

### Natural checkpoint

After **Plan 4**, the engine + wiring is complete and live-smokeable (`--episode-mode --real-llm`) on auto-picked repos. That's the right point to pause, watch a run, and confirm cue density/pacing before doing chat (5), memory (6), and verdict (7).

---

## Who should run what

- **Best path:** execute the whole set in **one subagent-driven session** (superpowers:subagent-driven-development) in order 1→7 — fresh subagent per task, spec + code-quality review between tasks. Whoever drives needs the context below; the session that wrote these plans has the most.
- **Splitting across fresh sessions you launch:** fine, but **only sequentially** — e.g. "session A does Plans 1–4, then session B does 5–7 once 1–4 are merged." Do NOT launch 5–7 before 1–4 exist (they import/extend it). There is no parallel speedup available here because the dependency chain is linear and the loop file is shared.

---

## Context a fresh Claude Code session MUST have (for any plan)

Paste/point the session at these so it builds on the right state:

1. **The spec:** `docs/superpowers/specs/2026-05-27-episode-v2-design-and-plan.md` (decisions + landmines + cherry-pick map).
2. **The specific plan file** for the task (full code + TDD steps are in it).
3. **The standing rules (non-negotiable):**
   - **No `git add` / `git commit`** — including subagents. Each task ends with a **report only** (changed files, `uv run pytest -q` result, uncertainty).
   - **Episode mode is OFF by default**; the **reactive path must stay unchanged** (it's the default + the fallback).
   - Tests run **from `showrunner/`** with `uv run pytest -q` (and `stream_orchestrator/` for the overlay tests).
4. **The working-tree reality (IMPORTANT — not a clean baseline):** `dev` is at commit `dacad03`, but the **working tree has uncommitted in-flight work** that the build sits on top of: the kept `browser_director.py` click-rule edit, `script_producer/cues.py` op-sync, `config.toml`, and the **already-built chat/leaderboard overlays** (`http_server.py` readers+routes, `queue.html`/`ticker.html`/`leaderboard.html`, `test_queue_overlay.py`). Build against the **current tree**, not a fresh `dacad03` checkout.
5. **Baseline test caveat:** the suite currently has **3 failing director tests** (`text=`-navigation-click). They are **fixed by Plan 3, Task 2** (and the new positive test). So:
   - Building Plans 1, 2 → the 3 failures are still present and EXPECTED; a plan must not ADD new failures.
   - After Plan 3 → the suite is fully green and must stay green.
6. **Prereqs for a live `--episode-mode` smoke:** `--real-llm` (episode authoring needs a real LLM) and `--scout-navigation-mode shadow_preflight` (capture needs the hidden browser). With the chat queue: run `scripts/05-run-chat-ingester.sh` and pass `--chat-queue-db state/chat_queue.sqlite`.

---

## Recommended execution order (copy/paste-able)

```
Plan 1  Rich Capture            (engine foundation; testable against fakes)
Plan 2  Episode Author          (needs 1)
Plan 3  Grounder                (needs 1,2; turns suite fully green)
Plan 4  Runtime Wiring          (needs 1,2,3)
   ── live smoke: --episode-mode --real-llm on a seed repo; watch cue density/pacing ──
Plan 5  Chat Wiring + Seeding   (needs 4; + ingester for the live test)
Plan 6  Cross-Episode Memory    (needs 5)
Plan 7  Verdict Persistence     (needs 4–6; closes the leaderboard test gaps)
```

All report-only, no commits.
