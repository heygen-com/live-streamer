# Episode v2 — Reactive-Native Episode System (Design + Plan)

**Date:** 2026-05-27 · **Author:** Claude (no mentor) · **Branch base:** `dev` @ pre-episode reactive baseline (542 tests). The previous episode system is archived on `episode-system-archive` (cherry-pick ideas/code from there; do not run it).

> **Implementation plans:** the 7-plan build set + execution guide (dependencies, sequencing, fresh-session context) lives in [`docs/superpowers/plans/2026-05-27-episode-v2-INDEX.md`](../plans/2026-05-27-episode-v2-INDEX.md).

## Where we've been (so we don't repeat it)

- **Old reactive system:** great autonomy (scout picks pages, navigates, clicks, hops repos), reuses a solid runtime (director, executor, pusher, word-tracker, memory). Weakness: scene-by-scene → thin/repetitive cues, no arc coherence, occasional stalls, and the planner authors `highlight` on **offscreen** text → director rejects → falls back to `wander` (the "few cues / no scrolls" we just saw live).
- **Episode v1 (archived):** good kernel (one-call arc + deterministic cue grounding) but **over-built** (parallel queue/manager/reconciler/lease) and **over-constrained** (README-on-root, no clicks/navigation) — it *lost* the autonomy and concentrated bugs in the pre-compile-vs-live reconciliation layer.

**Episode v2 = the v1 kernel (one-call arc + deterministic grounding) running natively on the old reactive runtime, with the old autonomy intact, and a much thinner runtime layer.**

## Requirements (yours, verbatim intent)

0. **Chat-driven queue is the product (DO NOT lose this).** Viewers drop GitHub URLs in Twitch chat; those repos are roasted **with priority**; the queue overlay shows NOW ROASTING / UP NEXT; the verdict is attributed to the submitter. Scout-picked repos are the **filler** when the chat queue is empty — not the main loop. (This was absent from the first draft; it is launch-critical — see Component 6.)
1. A great roast/judge flow over a repo's README with **lots of cues** — scrolls, points, highlights, etc.
2. A **hidden browser that navigates / checks things out / knows exactly what's there**, then plans the **whole episode** (all narration + cues/actions) up front.
3. The **full README goes into the LLM.**
4. **Memory / history** — keep history, or at least summaries, across episodes.
5. A **verdict with a hidden 0–100 score** per repo, on a harsh bouncer curve, **persisted durably** so a leaderboard can rank across the whole run (the in-memory history dies on restart).
6. Combine the best of both; add new where it helps.

## The crux, answered against the code

We cannot know GitHub's rendered anchors/selectors/README without loading the page (server-rendered HTML). But **one navigation + one rich snapshot** (`browser_scout.snapshot_page`) gives **everything** to author every cue: full README text + each heading as `{id, label, selector}` + indexed elements `{selector, text, href, affordances}` + file tree + About + activity. So the hidden browser navigates **once** (optionally a small, bounded set of linked pages — see Capture), produces a complete **evidence bundle**, and the LLM authors the whole episode from it. No per-cue navigation, no agentic browse loop.

**Why dense cues + scrolls come out reliably this time:** v2 cues are **anchor/selector/text/href based**, chosen from the snapshot's real index — not the LLM guessing offscreen `highlight` targets. A `scroll_to_anchor(id, selector)` re-resolves at fire time; a `point text=<short unique quote>` resolves live. So cues are **divergence-tolerant by construction**, which both fixes the "highlight offscreen → reject → wander" failure *and* removes the need for a heavy fire-time reconciler.

---

## Architecture

```
            ┌─────────────────────────── reused from the reactive system ───────────────────────────┐
 chat queue (priority) / scout (filler) → next repo ──► hidden BrowserExecutor.navigate + snapshot_page  (CAPTURE)
                                          │  evidence bundle: full README + anchors + element index
                                          ▼
                              EPISODE AUTHOR  (ONE LLM call)
                              full README + anchor/element index + memory
                                          │  → ordered scenes: {beat, narration, cue_intents[]}
                                          ▼
                              GROUNDER  (deterministic, 0 calls)
                              cue_intents → real cues (scroll_to_anchor id+selector /
                              point|highlight element:N or short-unique text= / click href);
                              density check; compile_segment validation
                                          │  → list[SegmentPlan]  (ordinary scenes)
                                          ▼
                              SCENE QUEUE  (thin: hold the episode's scenes, compile-ahead)
                                          ▼
            reactive RUNTIME (reused as-is): pusher → ShowrunnerRuntime → word_tracker sync →
            BrowserPipeline → BrowserExecutor (cues fire on the VISIBLE browser, synced to speech)
            └──────────────────────────────────────────────────────────────────────────────────────┘
 MEMORY: RepoRoastState (per-repo coverage) + episode-summary history → fed into the AUTHOR call
 VERDICT: AUTHOR emits {score 0-100, line} → on episode end → durable verdicts.sqlite → /overlay/leaderboard
 SEEDING: chat queue (viewer GitHub URLs, PRIORITY) → else scout (filler); submitter attributed to the verdict
 FALLBACK: on author/ground failure, large URL divergence, or queue starvation → the reactive planner
```

**Net new code vs the reactive baseline:** an `episode_author` (1 call + prompt, **emits the verdict+score**), a `grounder`, a thin scene-queue, episode-summary memory, a **durable `verdicts.sqlite` + `/overlay/leaderboard`** read endpoint, **chat-queue seeding** (dequeue submissions with priority, attribute the submitter, `mark_fired`), and wiring in the loop to (a) author-an-episode when on a repo, (b) push its scenes through the existing slot/pusher, (c) **seed the next repo from the chat queue first, scout only as filler** when the episode ends. **Deleted vs v1:** the heavy `ChunkReconciler` dependency-chain + the lease object — **but a minimal URL-match divergence guard is kept** (cues self-correct *within* a page; the guard handles cross-page divergence once episodes navigate) — and the README-on-root/no-click constraint.

---

## Components

### 1. CAPTURE — evidence bundle (reuse `browser_scout` + hidden `BrowserExecutor`)
- Navigate the hidden/preflight executor to the repo root; `snapshot_page` with **raised limits** (full-ish README: `max_text_chars` ↑ to ~12k, `max_repo_headings` ↑ to ~24). One snapshot.
- **Bounded multi-page option (the "checks things out" part):** if the bundle is thin or the repo links a demo/docs folder worth covering, the hidden browser may navigate to a **small, fixed set** of linked pages (e.g., the README blob, a `docs/`/`examples/` folder, the homepage) and snapshot each — a **deterministic pre-scan, not an LLM loop**. v1 ships single-page (root); the bundle is a list so multi-page is additive.
- Output: `EvidenceBundle { repo_url, readme_text (full), anchors[{id,label,selector}], elements[{index,selector,text,href,affordances}], file_tree, about, activity }`.

### 2. EPISODE AUTHOR — one LLM call (new)
- **Input:** the full README + the anchor/element index + **memory** (current repo coverage + recent episode summaries + global rules).
- **System prompt:** reuse the show's voice/persona/safety (commentator voice, banned narrator-isms, README-first arc, 80/20 roast/respect) — framed as "author the WHOLE roast arc as ordered scenes." Tolerant JSON parse (strip ```json fences, raw_decode — the v1 bug we will not repeat). Carry a **bouncer 0–100 calibration ladder** (anchor examples: what a 15 / 35 / 60 / 80 repo looks like) so the score is a *consistent* harsh curve, not vibes — the LLM-judge calibration technique; the repo must EARN a high score. **Density contract:** a dense beat names **4–6** receipts; the cursor should land on something roughly every **2–3 s**. Pull the shared `SHOW_VOICE` block out of the reactive `STABLE_SYSTEM_PROMPT` so the author and the reactive fallback stay consistent — do NOT reuse the whole `STABLE_SYSTEM_PROMPT` body (its `authored_shots`/Stacks mechanics are a different output model than `cue_intents` and confuse the author — this was the v1 storyboard bug).
- **Output:** ordered scenes, each `{beat, narration (~16-24s), cue_intents[]}` where a cue_intent references a **real** anchor id / element index / exact README quote / link href from the bundle — PLUS, on the verdict scene, a **`verdict: {score: int 0-100, line: str}`** field. `line` is the spoken verdict; `score` is the hidden orderable signal (NEVER spoken; surfaced later only on the leaderboard/scorecard). The score is decided here, in this one call — **no extra LLM call.** The prompt **requires a cue_intent for every concrete on-page thing the narration names** (the hard visual-follow rule).
- **Budget:** 1 call for repo-roast (the bundle is the evidence, and the verdict+score ride it). A capped (≤1) repair call only if grounding finds an important scene with zero groundable cues.

### 3. GROUNDER — deterministic cue construction (new, pure code)
- `quote` → `highlight text=<shortest unique ≤12-word span verified in README>`; `item`/heading → `point text=<short unique>` or `scroll_to_anchor`; visible link/folder → `click css=a[href$=…]`; section move → `scroll_to_anchor(id, selector)` (carries **both** `target=id` and `value=selector` — the executor reads the selector from `value`).
- **Uniqueness is SECTION-SCOPED, not whole-README (this is the density fix).** v1 checked `text=` uniqueness against the *entire* README body, so any receipt naming a common word ("install", "npx", "examples", "usage") wasn't unique → got **silently dropped → thin cues**. v2 checks uniqueness within the receipt's **section snippet first** (where the cursor already is after the reveal/handoff scroll), widening to the body only if needed. This recovers the bulk of dropped cues and is more correct (first-occurrence matching is right there).
- **Degradation ladder, not hard-drop.** A receipt that won't ground uniquely tries, in order: (1) a shorter exact sub-quote, (2) `point` the section heading/anchor it belongs to, (3) an ambient drift cue, (4) skip. (v1 just skipped, killing density.)
- **Ambient-drift floor — the "screen is never still" rule (hard product requirement).** No scene may leave the cursor idle for **> ~2.5 s** between cues. When a beat's receipts are sparse, interleave a gentle `wander`/drift; confirm `idle_wander` actually runs during episode scenes (verify the executor mouse-lock interplay so real cues still win). A still browser reads as "frozen / not live."
- `element:N` is **snapshot-bound** — it indexes the CAPTURE snapshot, not the live DOM at fire time. It is safe only when the visible browser is at the **same page/state** as capture (within-repo, pre-navigation). After a navigation cue the index can go stale, so prefer `href`/`anchor`/`text=` and treat `element:N` as a **last-resort fallback** gated by the URL-match guard (see "Divergence guard" below). Otherwise cues are anchor/selector/text/href → resolve live at fire time → divergence-tolerant.
- **Density check:** a scene naming N on-page things should ground to ≈N passive cues; **0 `under_grounded` scenes reach the queue** (recover via the ladder, don't just log). Target ≈ **8+ cues per ~20 s scene** end-to-end (≈1 cue / 2–2.5 s).
- Validate each scene with `compile_segment` (max-cap; re-validate after any trim so no cue anchors to trimmed text). Reuse `BrowserDirector` for safety checks on any `click`/`navigate` cues (host-lock, visible-link discipline).

### 4. SCENE QUEUE — thin (new, small)
- Hold the episode's grounded scenes; the pusher pulls one per runway gate; compile-ahead the *next* episode while the current plays. **Drop the heavy v1 chain/lease — but keep ONE minimal URL-match guard** (the reuse-delta is explicit: "keep the reconciler simple — URL-match; it matters *more* once episodes navigate"). Within a static repo page, points/scrolls/highlights self-correct (they re-resolve live), so no guard is needed. **But once a scene includes a navigation cue (click/back/dig → new URL), the next scene's visual cues assume that page loaded.** If the prior nav failed, the live URL diverges and the next scene's points/highlights land on the wrong page. So at scene-fire time: **if the scene's `expected_start_url` ≠ the live URL, skip that scene's visual cues (narration still finishes cleanly — no page-yank) and hand the rest of the episode to the reactive fallback.** This is the v1 reconciler's *large-divergence* case only — a 5-line URL check, not the dependency-chain machinery. (A late marker for a finished scene is still harmless; cues are idempotent-ish.)

### 5. RUNTIME — reuse as-is
- `ShowrunnerRuntime`/pusher, `BrowserPipeline` + `word_tracker` sync, `BrowserExecutor`. Episode scenes are ordinary `SegmentPlan`s; they flow through the existing path. **No new pipeline/reconciler.**

### 6. EPISODE SEEDING — chat queue FIRST, scout as filler (reuse)
**This is the product loop (Requirement 0), and the first draft omitted it entirely.** When an episode ends, choose the next repo by priority:
1. **Chat queue (priority):** `ChatRequestQueue.peek_head()` — if a viewer-submitted repo is pending, that is the next episode. Capture it, author its roast, and on completion `mark_fired(id)` (so the queue overlay advances NOW ROASTING → next). The **submitter handle travels with the episode** → into the `EpisodeSummary` → into the durable verdict record (Component 7), so the verdict is attributed and a viewer leaderboard is possible.
2. **Scout (filler):** only when the chat queue is empty, reuse `scout_next_page` to pick a trending/interesting repo. This keeps the show alive between submissions — it is NOT the main loop.

- **chat_ack scene:** when a chat submission is dequeued, prepend a short **chat-ack** scene (1–2 lines, **0 LLM calls** — pre-baked/deterministic, or the existing reactive ack author) that names the submitter + bridges from the prior beat into their repo before the roast begins. This is the existing chat-boss behavior; preserve it.
- **Transition scene:** between repos, a short transition (reuse the existing scout-handoff) moves the *visible* browser to the next repo. This is the autonomy v1 dropped.
- **Bad/abusive submission:** the light `url_filter` (private/404/non-GitHub/abusive) gates submissions; a bad URL is skipped with a one-line quip (`mark_skipped`), never dead air.
- **Hidden-browser access (the lease, minus the heaviness):** the single hidden/preflight executor is shared by capture, the reactive scout, and chat-ack preflight. Keep a **light mutex/flag** so capture and scout never drive it simultaneously — not the v1 lease object, just a "hidden browser busy" guard with non-blocking defer.

### 7. MEMORY + VERDICT RECORD (extend the reactive primitives)
- Reuse `RepoRoastState`/`update_show_state` for per-repo coverage (beats, used phrases, critiques, verdict) — feeds the author so it doesn't repeat itself within a repo.
- Add an **episode-summary history** (bounded deque): after each episode, store `{repo, verdict, what_was_covered, ending_state}`. Feed the last few summaries into the author call for cross-repo continuity.
- **Durable verdict record (REQUIRED for the leaderboard — the in-memory deque is NOT enough).** The summary deque is bounded and dies on restart, so it cannot back a leaderboard that ranks across the whole run/week. Write each completed verdict to a small, self-contained, **fail-safe** `verdicts.sqlite`: `{repo, owner_name, score, verdict_line, submitter (chat handle | "house"), episode_id, ruled_at, tags_json, session_id}`. Written on episode completion (lifecycle, NOT push-time). A fail-safe read endpoint (`/overlay/leaderboard`, same pattern as `/overlay/chat_queue`) feeds the leaderboard/scorecard overlays. This store + the overlays are **our own code, uncoupled** from the episode engine; the only touch-point is one write call at episode completion.
- **Duplicate repo (already ruled):** before authoring, check `verdicts.sqlite`; if the repo was already scored, prefer a short **callback** ("we did this one — 22/100") over a full re-roast — avoids stale repeats, free engagement beat.
- (Optional) persist the coverage/summary memory via the existing `EventLog` for multi-day continuity.

---

## Phased implementation plan

Each phase: episode mode **OFF by default**, reactive path **byte-for-byte unchanged**, tests added, `uv run pytest -q` stays green (baseline 542). No commits unless you ask.

- **Phase 1 — Rich capture.** Re-add `BrowserExecutor.snapshot(*, limits=None)`; an `EvidenceBundle` builder over `snapshot_page` (full README + anchors + element index), with truncation logging. *Tests:* bundle includes full README + anchors-with-selectors + element index from one snapshot; deterministic bound.
- **Phase 2 — Episode author + prompt.** The 1-call author + the episode-author system prompt (reuse voice) + tolerant parse (fence-strip) + scene/cue-intent dataclasses. *Tests:* parses fenced/prose-wrapped JSON; emits ordered scenes with cue_intents; tolerant of garbled fields.
- **Phase 3 — Grounder.** intent→cue mapping, `text=` uniqueness, `scroll_to_anchor` id+selector shape, density check, `compile_segment` validation + no-stale-anchor. *Tests:* each intent kind; uniqueness/degrade; scroll cue carries value=selector; density assertion; over-cap trim re-validates.
- **Phase 4 — Scene queue + run through the reactive pusher + URL-match guard.** Author → ground → queue → existing slot/pusher pushes scenes one at a time. Behind an episode-mode flag; reactive default. Add the minimal URL-match divergence guard (Component 4). *Tests:* an authored episode's scenes push in order through the existing runtime (fakes); fallback to reactive when the queue is empty / author fails; a scene whose `expected_start_url` ≠ live URL skips its visual cues + hands off (narration not touched).
- **Phase 5 — Episode seeding: chat-queue FIRST + scout filler + transition.** Episode ends → **dequeue a chat submission with priority** (`ChatRequestQueue.peek_head`; capture; author; `mark_fired`; submitter threaded), else scout a filler repo; chat-ack scene on dequeue; transition scene between repos; hidden-browser mutex. *Tests:* a pending chat submission is chosen over scout; submitter travels to the summary; `mark_fired` on completion; bad URL → `mark_skipped` + quip; scout only fires on empty queue; capture/scout never drive the hidden browser concurrently.
- **Phase 6 — Memory + verdict record + scoring.** RepoRoastState + episode-summary history into the author; anti-repeat across episodes; **author emits `verdict {score, line}` with the calibration ladder**; write each completed verdict to the durable `verdicts.sqlite`; fail-safe `/overlay/leaderboard` read endpoint; duplicate-repo callback. *Tests:* author input carries coverage + recent summaries; repeated content suppressed; verdict parsed + persisted with submitter; leaderboard endpoint fail-safe on missing/corrupt DB; duplicate repo → callback path.
- **Phase 7 (optional, later) — bounded multi-page capture** (demo/docs/folder pre-scan) for richer episodes; capped, deterministic. **Leaderboard / verdict-scorecard / BRB overlays** (consume `verdicts.sqlite`) also live here — post-launch per the launch-readiness roadmap (Lean v1 records verdicts but ships the leaderboard later).

## Guardrails / non-goals
- 1 LLM call per repo-roast episode (the snapshot is the evidence, and the verdict+score ride it); ≤1 repair; no agentic browse loop.
- Episode mode OFF by default; reactive is the default + the fallback; reactive tests stay green.
- Cues are anchor/selector/text/href based (divergence-tolerant) → **no heavy fire-time reconciler, but keep the one minimal URL-match guard** for cross-page divergence (episodes navigate now).
- **Chat queue drives the show; scout is filler.** Never lose the live viewer-submission loop or submitter attribution.
- **The verdict score is hidden** (never spoken) and **persisted durably** (`verdicts.sqlite`) — the in-memory summary deque does not back the leaderboard.
- **The screen is never still** — every scene keeps the cursor working (ambient-drift floor; no >2.5s idle); `0 under_grounded` scenes reach the queue.
- Reuse the reactive runtime/director/executor/scout/memory; add only the author + grounder + thin queue + episode memory + verdict record + chat seeding.
- Not a parallel system; not README-on-root-locked; not a rewrite of the runtime.

---

## Review notes (2026-05-27 — gaps closed before "final")

This draft was reviewed against the full system + the reuse-delta + the launch-readiness roadmap. Six things were missing/wrong and are now folded in above:
1. **Chat-driven seeding was entirely absent** — the product loop. Added as Requirement 0 + Component 6 (chat queue priority, chat-ack, submitter attribution, bad-URL skip).
2. **No structured score / no calibration / no durable persistence** — added the `verdict {score,line}` author output, the bouncer 0–100 calibration ladder, and the durable `verdicts.sqlite` + `/overlay/leaderboard` (the in-memory deque can't back a leaderboard).
3. **Cue density mechanics were under-specified** — the real density killer is whole-README uniqueness; fixed with section-scoped uniqueness + a degradation ladder + the ambient-drift floor (the "never still" rule).
4. **Reconciler deleted entirely — contradicts the reuse-delta** ("keep it simple: URL-match; matters more once episodes navigate"). Restored as a minimal cross-page URL-match guard (not the heavy chain).
5. **`element:N` divergence caveat** — it's snapshot-bound; safe pre-navigation only; last-resort under the URL guard.
6. **Hidden-browser contention** (capture vs scout vs chat-ack) — kept a light mutex in place of the v1 lease.

Out of scope here (tracked in the launch roadmap, not this engine doc): Twitch egress (manual OBS v1), launchd/unattended ops, cost guardrail, external alerting, the launch-readiness metrics gate.

---

# Implementation Detail (self-contained for a fresh session)

> Everything below is for a new Claude session with no memory of how we got here. `cd showrunner && uv run pytest -q` → **542 passing** on `dev` (pre-episode baseline). The previous episode system is on branch **`episode-system-archive`**; read its files with `git show episode-system-archive:<path>` to **cherry-pick** the hard-won bits (see the Cherry-pick map). Do **not** run that branch.

## A. Reactive primitives to REUSE (exact symbols, files, behavior)

**Capture / scout — `showrunner/showrunner/browser_scout.py`, `browser_director.py`, `autonomous_loop.py`:**
- `snapshot_page(page, limits: ScoutLimits = ScoutLimits()) -> PageSnapshot` — one navigation's worth of evidence from the live DOM.
- `ScoutLimits` defaults: `max_text_chars=4_000`, `max_viewport_text_chars=2_000`, `max_viewport_elements=32`, `max_buttons=24`, `max_repo_headings=12`. **Episode capture must pass a bigger one** (e.g. `max_text_chars=12_000`, `max_repo_headings=24`) — see Landmine #4.
- `PageSnapshot(url, title, visible_text, viewport_text, viewport_elements: tuple[dict], scroll_state: dict, visible_buttons, repo_map: RepoMap|None)`. `viewport_elements` dicts carry `{index, selector, text, href?, affordances:[type|click|navigate|read]}`.
- `RepoMap(owner, name, about, homepage_url, anchors: tuple[RepoAnchor], file_tree: tuple[RepoFileTreeEntry], has_docs_folder, has_examples_folder, package_files, activity: RepoActivity|None)`. `RepoAnchor(id, kind, label, selector)` — README headings (`h1/h2/h3`) with `id` + live `selector` (`css=#id` or `text=label`); `kind ∈ {readme_heading, about_description, homepage_link, readme_root}`. `RepoFileTreeEntry(name, kind)`. `RepoActivity(last_commit_text, open_issues_text, open_prs_text, releases_text)`.
- `BrowserExecutor.snapshot()` in the baseline takes **no args** — Phase 1 adds `snapshot(*, limits=None)`.
- Scout: `LLMScenePlanner.scout_next_page(context: ScenePlannerContext) -> ScoutResult(url, topic, source_label, fallback_url)` (LLM picks a URL; does NOT navigate). `AutonomousLoop._maybe_scout_page(...)` + `_preflight_target(target_url, topic)` (navigates the **hidden/preflight** executor once + snapshots → stashes `_pending_preflight_page`). `SCOUT_SYSTEM_PROMPT` in `llm_scene_planner.py`.

**Scene + cue types — `segment_plan.py`, `cues.py`, `llm_scene_planner.py`:**
- `BrowserCue(op: str, target: str|None=None, value: str|None=None, lead_ms: int=0)`.
- `SegmentCue(anchor: str, cue: BrowserCue, occurrence: int=1)` — `anchor` MUST be a substring of the narration.
- `SegmentPlan(title, narration, cues: tuple[SegmentCue,...], source: str|None)`.
- `ScenePlannerResult(request: BrowserSceneRequest, plan: SegmentPlan, raw_response, used_fallback=False, fallback_reason=None, scene_attempt_count=1, repair_reasons=())` — the unit the loop pushes.
- `cues.ALLOWED_OPS` includes: `navigate, navigate_address_bar, google_search, click, type, scroll, scroll_to_anchor, scroll_to_element, point, highlight, wander, back, forward, new_tab, switch_tab, close_tab`. **There is no `wait` op** (a prior draft listed one). `PAGE_CHANGING_OPS` / `VIEWPORT_CHANGING_OPS` classify them; after a viewport-scroll the reactive director allows only `wander` to follow.
- `compile_segment(plan) -> CompiledSegment` (`segment_plan.py`): enforces **only the MAX 26s cap** (`MAX_SEGMENT_SPEECH_SEC=26.0`; the 16s floor `MIN_SEGMENT_SPEECH_SEC` is checked in the reactive planner, not here) and raises `SegmentPlanError` if a cue `anchor` isn't a substring of the narration. `estimate_speech_seconds(text)`, `DEFAULT_WORDS_PER_SECOND=2.5`.
- `parse_scene_request(raw, page, fallback_url)` + `_loads_object(raw)` — the reactive JSON parser **already strips ```json fences + uses raw_decode** (copy this for the episode author — see Landmine #1).
- `BrowserDirector.build_scene(request) -> SegmentPlan` — validates/resolves cues: visible-link→click discipline, host-lock, README-first, **scroll-last** (a viewport-changing cue must be the last visual cue; only `wander` may follow), selector-shape (`element:N`/`text=`/`css=`/`role=`).

**Runtime — `runtime.py`, `commit_queue.py`, `browser_pipeline.py`, `autonomous_loop.py`, `script_producer/word_tracker.py`:**
- `ShowrunnerRuntime.accept_plan(plan, segment_id) -> CommitResult(accepted, segment_id, reason)`; `push_next_if_needed() -> PushResult(pushed, reason, segment_id, runway_sec)` (**peeks** the commit queue, **pops only on a successful append** — Landmine #6). `CommitQueue.peek_next_for_speech/pop_for_speech/plan/commit`.
- The loop's pipelined workers: `_planner_worker` fills a **1-deep `_planned_slot`** (coordinated by `_plan_ready`/`_slot_empty` asyncio.Events); `_pusher_worker` pushes the slot when runway < `heygen_push_below_sec` (default 55) AND `len(_in_flight) < max_in_flight_scenes` (default 3, via `_scene_push_budget_exhausted`); `_watcher_worker`/`_resolve_in_flight_once` counts BROWSER_ACTIONs per segment and marks complete/abandoned. **Episode v2's queue replaces/augments the 1-deep slot** (Phase 4).
- `BrowserPipeline.handle_event(event)` consumes markers from `subscribe_segments` SSE and executes cues via `BrowserExecutor`. `word_tracker` fires each cue when the avatar speaks the cue's `anchor` word (markers anchored to words). `IdleWander` keeps the cursor alive between cues.

**Memory — `show_state.py`, `memory.py`, `event_log.py`:**
- `RepoRoastState` (per-repo scoreboard: `current_repo, current_page_kind, covered_beats, used_phrases, used_critiques, callback_cooldowns, scenes_on_current_repo, readme_overview_done, phase`) + `update_show_state(prev, *, spoken_text, repo_owner_name, page_url, page_title=None, scene_source=None) -> RepoRoastState`. `scene_source` in `{safe_fallback, scout_handoff}` is treated as scaffolding (does NOT advance coverage) via `_INSPECTION_BLOCKING_SOURCES`.
- `compact_memory(event_log, current_state) -> PromptMemory(recent_summary, ...)` — event-log-derived rolling summary.
- `EventLog(db_path).open()` (sqlite WAL): `append(StreamEvent)`, `recent(limit)`, `by_type(EventType, *, limit)`, `latest_segment_state(segment_id)` (there is **no** `by_segment`), `upsert_memory_snapshot(key, summary, updated_at, source_event_id)/memory_snapshots()`. **Use this (or a sibling table) for durable verdict/leaderboard persistence — Component 9.**

**Runner — `tools/run_autonomous_loop.py`:** constructs `BrowserExecutor` (visible) + a **preflight** `BrowserExecutor` (hidden, `headless=True`, only when `scout_navigation_mode=="shadow_preflight"` — Landmine #7), `LLMScenePlanner`/`FailoverScenePlanner` (+ `AnthropicSceneClient.from_env`, `DebugSceneClient` mirroring LLM req/resp to M1 `/debug`), `BrowserPipeline`, `ShowrunnerRuntime`, `AutonomousLoop`. Flags: `--real-llm`, `--headed`, `--scout-navigation-mode`, `--lock-to-host`, `--public-interactive-hosts`, `--max-scenes`, `--timeout-sec`, `--orchestrator` (default `http://127.0.0.1:8765`), `--initial-url` (default `https://github.com/trending`). It loads `.env` from sibling modules for `ANTHROPIC_API_KEY`.

## B. Component 8 — Chat-driven queue (Requirement 0; this is the PRODUCT)

Already largely built in the reactive baseline — **reuse it**, don't rebuild:
- `ChatRequestQueue(db_path)` (`chat_request_queue.py`): `open/close`, `peek_head() -> ChatRequest|None`, `mark_fired(id)`, `mark_skipped(id, reason)`, `mark_failed(id, reason)`. `ChatRequest(id, twitch_user, twitch_msg_id, github_url, github_repo, ack_text, ack_source)`. The `chat_ingester/` module + `scripts/05-run-chat-ingester.sh` write the DB from Twitch.
- The loop already accepts `chat_queue: ChatRequestQueue|None` and `_maybe_dequeue_chat_request()` peeks it, builds a chat-ack scene (`_build_chat_ack_scene`: ack narration + a `navigate` cue to `github_url`, anchored near the end of the narration; bad URLs get a `wander` apology, no navigate), shadow-preflights the repo, and `mark_fired`s.
- **v2 change:** make the chat queue the **episode source of truth**. At each episode boundary, `peek_head()` FIRST → if a chat repo is pending, the **next episode is that repo** (seed capture from `github_url`), carry `submitter=twitch_user` through the episode, and `mark_fired` on start. Only when the queue is empty does `scout_next_page` pick a **filler** repo. The episode's verdict scene names the submitter ("@user, your repo scores…"). Overlays `stream_orchestrator/.../queue.html` + `ticker.html` (NOW ROASTING / UP NEXT) live on `episode-system-archive` — wire them to the queue state.

## C. Component 9 — Verdict, hidden 0–100 score, durable leaderboard (Requirement 5)

**New. Distinct from `verdict_eligibility`.** `verdict_eligible(state) -> VerdictEligibility(score: int 0–6, ...)` only **gates whether a verdict scene is allowed** (how many of 6 evidence categories are covered). The 0–100 rating is separate:
- **The host decides the score (LLM-judge — the chosen model, NOT a deterministic rubric).** The episode author emits `verdict: {score: int 0-100, line: str}` **in its single authoring call** (Component 2) — the avatar roasts freely and attaches its own number. The harsh curve is engineered with a **bouncer calibration ladder** in the prompt (anchor examples: what a 15 / 35 / 60 / 80 looks like — the LLM-judge calibration technique), so it's consistent without being a fixed rubric. The score is **hidden** from narration (surfaced only on the leaderboard/scorecard). *Rationale: the show's value is the host's subjective, sarcastic take; a deterministic rubric would divorce the leaderboard from what viewers actually heard. (Optional later: log a few cheap observable signals — has-tests/CI, README length, last-commit recency — as a consistency cross-check in `tags_json`, NOT as the score source.)*
- **Persist durably** (in-memory history dies on restart): a `RepoScore` row per repo — `{repo_owner_name, submitter, score, verdict_line, tags_json, episode_id, ended_at, session_id}` — written to a self-contained, fail-safe `verdicts.sqlite` (same pattern as `_read_chat_queue_overlay`), or a `repo_score` table on the `EventLog`. A leaderboard query ranks across the whole run; `/overlay/leaderboard` reads it fail-safe.
- The host's spoken verdict stays freeform; map score→tier only if you want an on-air label (the existing vocabulary — Ship It / Needs Receipts / Investor Theater / README Wearing A Blazer / … — as flavor, never a fixed category the host must pick from).

## D. Known landmines (these bit us — DO NOT repeat)

1. **Parse ```json fences.** The author LLM wraps JSON in ` ```json … ``` ` despite "no markdown." Naive `json.loads` throws → 0 scenes → dead show. Strip the fence + `raw_decode` (copy `_loads_object`). *(v1 ran an entire show on breathers because of this.)*
2. **`scroll_to_anchor` MUST carry `value=selector`.** `BrowserExecutor._scroll_to_anchor` reads the live-DOM selector from `cue.value`, NOT `cue.target`; an empty `value` is a **silent no-op** (`ok=True, detail="no_selector"`, browser never moves). Emit `BrowserCue(op="scroll_to_anchor", target=anchor.id, value=anchor.selector)`.
3. **`text=` is first-occurrence substring.** `BrowserExecutor._locator("text=X")` → `get_by_text(X, exact=False).first`. A non-unique span highlights the WRONG element. Grounder must use the **shortest unique ≤12-word span** (overlapping-count unique) or degrade (section scroll → skip). *(The archived `_shortest_unique_span` already handles this incl. the overlapping-count subtlety.)*
4. **Episode capture must pass raised `ScoutLimits`.** Defining bigger constants is not enough — `snapshot_page` uses the default `ScoutLimits()` (4k chars / 12 headings) unless you pass them. *(v1 defined 12k/24 and never wired them → the storyboard saw 4k.)*
5. **Don't compile an episode on a non-repo page.** `github.com/trending` has no `repo_map` → empty anchors/README → useless cues. Episodes must be seeded onto an actual repo (a chat repo or a scouted repo). *(v1 live-ran on trending and produced nothing.)*
6. **Push-rejection leaves a stale committed segment.** `push_next_if_needed` peeks + pops-on-success; a non-deferral rejection leaves the segment queued and it can later push under the wrong bookkeeping. If you discard a queued scene, add a `CommitQueue.discard(segment_id)` and call it on the reject path.
7. **Hidden browser requires `scout_navigation_mode=shadow_preflight`.** Otherwise `preflight_executor is None` and capture has nothing to drive — fail fast / require it for episode mode.
8. **Reactive cue-poverty failure (seen live 14:33):** the planner authors `highlight` on **offscreen** text → director rejects "target not visible" → repair repeats a phrase → anti-repeat rejects → `safe_fallback` = `wander` breathers → **zero scrolls/points**. v2 avoids it by grounding cues from the **real snapshot index** and scrolling-to-section before pointing.
9. **`preplanning_block_timed_out` stall (seen live 14:33):** after a page-changing scene, the dirty-visible guard + preplanning block can wedge the planner into a 0.5s timeout loop and hang the show. Watch for it; it's a runtime issue both paths share.
10. **`cue_payload_invalid` on `wander`** (word_tracker side) recurs — investigate whether wander markers register; the breather cursor may not move.
11. **Don't tear down a predecessor's segment→chunk mapping while a successor still needs it** (the v1 unregister bug). v2 sidesteps this by not having a dependency-chain reconciler — but if you add cross-scene deps, keep the predecessor resolvable until the successor has fired.

## E. Cherry-pick map (reusable code on `episode-system-archive`)

`git show episode-system-archive:<path>` and adapt:
- `showrunner/showrunner/episode_grounding.py` — `_shortest_unique_span` (overlapping-count, Landmine #3), `_ground_receipt`, `_scroll_to_anchor_cue` (value=selector, Landmine #2), `_validate_and_fix_chunk` (compile_segment + no-stale-anchor + density), `_derive_dependency`. **This is the grounder — reuse most of it.**
- `showrunner/showrunner/episode_storyboard.py` — `parse_storyboard` (fence-strip, Landmine #1), `build_readme_context` (bounded README + outline + priority fill + truncation log), the storyboard system prompt composed from `STABLE_SYSTEM_PROMPT`.
- `showrunner/showrunner/episode_compiler.py` — `make_bridge_chunk` (breather), the capture→author→ground flow shape.
- `showrunner/showrunner/show_ledger.py` — the `ShowLedger`/`EpisodeSummary` memory shape for Component 7.
- `showrunner/tests/test_episode_grounding.py`, `test_episode_storyboard.py` — port the grounder/parser tests.
- The two design docs there: `docs/superpowers/specs/2026-05-27-episode-storyboard-compiler-design.md` and `…-reactive-reuse-delta.md`.

## F. Phase plan (refined — files + key signatures + test assertions)

Each phase: episode mode OFF by default, reactive byte-for-byte unchanged, tests green (≥542). No commits unless asked.

1. **Rich capture.** *Modify* `browser_executor.py` (`snapshot(*, limits=None)`). *Create* `episode_capture.py`: `EvidenceBundle` dataclass + `capture_repo(hidden_executor, url) -> EvidenceBundle` (navigate + `snapshot_page(limits=ScoutLimits(max_text_chars=12_000, max_repo_headings=24))`; log `truncated/chars_used`). *Tests:* bundle has full README + anchors-with-selectors + element index from ONE snapshot; deterministic.
2. **Episode author + prompt.** *Create* `episode_author.py`: `Scene`/`CueIntent` dataclasses, `parse_episode(raw)` (fence-strip + raw_decode), `author_episode(client, *, bundle, memory) -> list[Scene]`, the system prompt (compose from `STABLE_SYSTEM_PROMPT`; require a cue_intent per named on-page thing). *Tests:* fenced/prose JSON parses; ordered scenes with cue_intents; garbled-field tolerance.
3. **Grounder.** *Create* `episode_grounder.py` (port from archive): `ground(scenes, bundle) -> list[SegmentPlan]` — quote→`highlight text=<unique span>`, item/heading→`point`/`scroll_to_anchor(id,value=selector)`, link→`click css=a[href$=…]`; density check (`under_grounded`); `compile_segment` + no-stale-anchor. *Tests:* Landmines #2/#3 asserted; density; over-cap trim re-validates.
4. **Queue + push through reactive runtime.** *Modify* `autonomous_loop.py`: a thin scene queue feeding the existing `_planned_slot`/pusher when an `episode_mode` flag is on; fallback to reactive on author/ground failure or empty queue. *Modify* `commit_queue.py`: add `discard(segment_id)` (Landmine #6). *Tests:* an episode's scenes push in order through fakes; fallback when author fails; `compile_call_count == 1`.
5. **Chat-priority seeding (Component 8).** *Modify* `autonomous_loop.py`: at episode boundary, `chat_queue.peek_head()` first → seed capture from the chat repo (+`mark_fired`, carry submitter); else `scout_next_page` filler. *Tests:* chat repo preempts the scout; submitter carried; empty queue → scout filler.
6. **Repo-hopping + transition (Component 6).** Episode end → next source (chat or scout) → capture → next episode; short transition scene between repos. *Tests:* end triggers next-source selection; transition authored.
7. **Memory (Component 7).** *Create/port* episode-summary history (`show_ledger.py` shape) + feed `RepoRoastState` coverage + recent summaries into `author_episode`. *Tests:* author input carries coverage + summaries; cross-episode repetition suppressed.
8. **Verdict + 0–100 score + leaderboard (Component 9).** The **author** emits `verdict {score 0-100, line}` in its one call (LLM-judge, calibrated — NOT a separate deterministic `score_repo`). *Create* `verdict_record.py`: `VerdictRecorder` that, on episode completion, writes the `RepoScore` row to the fail-safe `verdicts.sqlite`; a `read_leaderboard(db) -> {...}` for the `/overlay/leaderboard` endpoint (fail-safe on missing/corrupt DB). Never block the show on it. *Tests:* author verdict parsed + persisted with submitter; harsh-curve sanity on fixtures (boilerplate scores low, clean repo higher); leaderboard reads across a simulated restart (durable); fail-safe on missing DB.
9. **(Optional) bounded multi-page capture** — demo/docs/folder pre-scan into the bundle; capped, deterministic.

## G. How to run + verify (4-terminal harness)

1. `scripts/02-start-avatar.sh` — Module 1 (HeyGen); wait for `supervisor.session_ready`.
2. `cd showrunner && uv run python -m tools.trace_live_e2e --duration-sec 900 --include-word-text --out-dir ../logs/live-run/trace 2>&1 | tee ../logs/live-run/trace.log`
3. `cd showrunner && uv run python -m tools.measure_media_playback --duration-sec 900 --url 'http://127.0.0.1:8765/?debug=1&clock=off&player_id=media-monitor' --out-jsonl ../logs/live-run/media.jsonl --summary ../logs/live-run/media-summary.json 2>&1 | tee ../logs/live-run/media.log`
4. `SHOWRUNNER_MAX_SCENES=8 SHOWRUNNER_TIMEOUT_SEC=300 scripts/03-run-autonomous-show.sh --native-viewport [--episode-mode] 2>&1 | tee logs/live-run/showrunner.log`

Chat: `scripts/05-run-chat-ingester.sh` (writes the chat queue DB the loop reads). Tests: `cd showrunner && uv run pytest -q`. **Watch:** real cues per scene (scrolls + points + highlights, not `wander`), `scroll_to_anchor` carrying a selector, the show staying on a real repo, the chat repo preempting filler, runway not collapsing, and no `preplanning_block_timed_out` stall.

## H. Prompt suggestions (concrete — the author system prompt)

The author system prompt = **SHOW_VOICE** (sliced out of the reactive `STABLE_SYSTEM_PROMPT`, shared with the reactive fallback so verdicts/voice stay consistent) + a **storyboard/author header** + the **calibration ladder**. Sibling detail: `cue-and-prompt-improvement-plan.md`.

### SHOW_VOICE (the shared slice — keep verbatim from `STABLE_SYSTEM_PROMPT` where it already exists)
- **Persona + bouncer** (`llm_scene_planner.py:159-160`): live software satirist, senior-engineer taste, *bouncer energy — the repo had to earn its way onto the show*. ~**80/20 roast/respect**. Mean toward the **artifact**, NEVER the author/person/identity.
- **Originality bar** (Poke principle): never a clichéd/stale burn; a dry, specific observation beats a generic dunk; err toward saying less over an unoriginal joke. **Enforced by `used_phrases` anti-repeat** — never reuse a phrase across scenes.
- **Restraint** (Poke): don't stack jokes — one burn lands per beat; earned praise is **rare**, which is *why* it lands.
- **Banned narrator-isms** (already in the prompt): "let me click/scroll/read", "I can see / I notice", "as an AI", "let's dive in", and AI-filler ("delve/leverage/robust/comprehensive").
- **Safety** (already in the prompt): roast stack/README/claims/demo-theater; never identity/appearance/protected traits; no login/pay/CAPTCHA/social-post.
- **Voice examples 1–8 already in `STABLE_SYSTEM_PROMPT`** (buried-install, AI-buzzword-salad, good-docs-rare-praise, claim-vs-reality, tech-stack-soup, AI-wrapper, empty-README-fine-code, anti-metadata-handoff) stay as the few-shot — they already nail the register; keep them in SHOW_VOICE.

### Author header (storyboard framing — replaces reusing the reactive `authored_shots`/Stacks mechanics)
- "Author the WHOLE roast arc as ordered scenes from this **static evidence bundle** (not a live browser)."
- Arc: about/pitch → README body (what it does) → install/quickstart → examples/demo → **verdict + one repair note**.
- **Density contract:** a dense beat names **4–6** concrete on-page receipts; the cursor lands on something every **~2–3 s**; under-naming is the failure mode.
- Every concrete on-page thing the narration names → a `cue_intent` (anchor id / element index / exact README quote / href from the bundle).
- Output ONE JSON: `{"chunks":[{"beat","narration","cue_intents":[{"kind","text","anchor",…}]}], "verdict":{"score":int,"line":str}}`. Strip ```json fences + `raw_decode` (Landmine #1).

### Verdict calibration ladder (write these bands INTO the prompt — this is the harsh bouncer curve)
Default posture: **assume garbage until the receipts prove otherwise**; the repo must EARN above ~60.
- **10–25** — empty/boilerplate README, no real install, AI-buzzword salad, abandoned. (most "trending-but-empty")
- **30–45** — the typical repo: pretty README, thin substance, buried install, marketing > receipts. (**the bulk land here**)
- **50–65** — solid-but-flawed: it works, some docs/tests, one or two real gaps.
- **70–85** — genuinely good: copy-pasteable install with expected output, real tests, honest claims, maintained. **Rare** ("you've ruined my evening").
- **90+** — exceptional; almost never.
Target shape: **median < ~40; 70+ in well under ~20% of repos; 85+ rare.** (Sanity-check against the first ~50-repo eval batch and tune the anchor examples.)

### chat_ack prompt (existing — keep as-is)
`CHAT_ACK_SYSTEM_PROMPT` in `llm_scene_planner.py`: the mid-show ack bridges from the prior beat into the viewer's repo, **names the submitter**, 16–26 words, skeptical/amused-prosecutor tone, no "as an AI", no explaining the queue/plumbing.

---

## Related docs
- `cue-and-prompt-improvement-plan.md` — the cue-grounding + prompt-slice detail (Places 1–5, sequencing).
- `2026-05-27-twitch-launch-roadmap.md` — egress, ops, cost, alerting, and the **launch-readiness metrics gate** (the measurable "is it live-ready?" checklist) that this engine feeds.
- `2026-05-27-episode-reactive-reuse-delta.md` — the reuse-the-reactive-engine framing this v2 implements.

---

# Post-audit verification & locked decisions (2026-05-27)

> **This section is the LATEST authoritative word.** It was written after a full end-to-end read of the live code, an industry-practice review, and a decision pass with the operator. **Where it conflicts with anything above, THIS wins.**

## Verification verdict

Read end-to-end on `dev`: `browser_scout`, `browser_executor`, `cues`, `segment_plan`, `browser_director`, `runtime`, `commit_queue`, `buffer_policy`, `autonomous_loop` (planner/pusher/watcher workers + chat dequeue + scout + preflight), `llm_scene_planner` (all three prompts + parser + scout + ack), `chat_request_queue`, `verdict_eligibility`, `show_state`, `memory`, `event_log`, `idle_wander`, `browser_pipeline`, plus the runner and the archive branch.

**The design's reactive-primitive claims are accurate** except the corrections below. Industry review (Browser-Use / Stagehand / SkyVern / WebVoyager / G-Eval / MT-Bench / RULERS) confirms: (a) one-shot upfront planning is sound **because our page is frozen at capture time**, provided every cue is re-validated against the snapshot or dropped (never best-effort); (b) the biggest reliability lever is **avoiding `getByText().first()`** — prefer the captured selector / role+name with uniqueness enforced; (c) the spoken verdict and the leaderboard number **must come from one judgment** (validates the LLM-judge decision).

## Corrected facts (fixed inline in section A)

- `EventLog` has `latest_segment_state(segment_id)`, **not** `by_segment`.
- **No `wait` op** exists in `ALLOWED_OPS`. After a viewport-scroll the reactive director allows only `wander` to follow.
- `compact_memory(event_log, *, current_state=...)` — `current_state` is keyword-only.
- Chat-ack is **not** strictly 0-LLM: there's an optional fire-time `LLMScenePlanner.generate_chat_ack(...)` that falls back to the ingester's pre-baked `ack_text`.
- **Landmine #3 mechanism, precisely:** `_locator("text=X")` returns `get_by_text(X, exact=False)` (the whole match set); the executor then picks the **first viewport-visible** match for `point`/`highlight` and `.first` for `scroll_to_anchor`/`scroll_to_element`. The wrong-element risk is real, but it's "first *visible* match," not a blind `.first`.

## Baseline reality (READ before building)

`cd showrunner && uv run pytest -q` on the current working tree = **539 passed, 3 failed** (NOT the "542 passing" stated above). Cause: **uncommitted edits in the working tree that the audit did not make** —
- `showrunner/showrunner/browser_director.py`: adds `_text_click_matches_navigation_link` → rejects `click text=README.md` when it matches a visible link. This breaks 3 tests: `test_authored_shots.py::test_authored_scene_rejects_navigation_click_before_later_shot`, `…::test_authored_scene_allows_final_navigation_click_handoff`, `test_public_interactive_clicks.py::test_director_still_allows_green_clicks_unchanged`.
- `script_producer/script_producer/cues.py`: extends its local `ALLOWED_OPS` to match the showrunner's newer ops.
- `stream_orchestrator/config.toml`: `avatar_id` swap (operator config, not code).

The director hardening **aligns with v2** (the grounder uses `css=a[href$=…]` for clicks, which this rule enforces). The 3 tests are **stale** — they author `click text=README.md`. **Decision: keep the hardening; update the 3 tests to `element:N` / `css=a[href]`.** Do **not** discard the uncommitted edits without operator sign-off — they may be in-progress work.

## Locked decisions (operator-confirmed 2026-05-27)

1. **Cue model — point-first, auto-scroll-to-center.** ~90% `point`, ~10% `highlight` (the one short quote per scene). **Both smooth-scroll their target to center** when it isn't already comfortably on screen (the executor already skips the scroll when the box is in view — `_resolve_locator_and_box`). Plain `scroll` stays as a rare escape hatch (end-of-scene drift / "scroll to nowhere specific"). Implementation: make the episode `point` path mirror `_highlight`'s `scroll=True` smooth-`scrollIntoView({block:'center'})` fallback instead of today's offscreen no-op.
2. **Drop "viewport-scroll-must-be-last" for the episode path; KEEP "page-change cue must be last."** The scroll-last rule only existed because the reactive planner authored against a frozen fold-snapshot (stale `element:N`) and because an offscreen `point` used to yank the page back. Episode cues resolve **live** (`text=`/`css=`/anchor) and are ordered top-to-bottom, so neither failure applies. But a `click`/`navigate` to a **new URL** must still be the scene's final cue (everything after it is on an un-captured page) — reuse the director's existing page-handoff-last check.
3. **`idle_wander`: LEFT AS-IS (operator choice).** Its random ~1.8–4s drift/scroll keeps running during episode scenes. This is **safe under the auto-scroll model**: any drift between cues is self-correcting because the next `point`/`highlight` re-centers its target. No suppression, no special-casing.
4. **Capture shows the WHOLE page, in document order (the key Phase-1 enabler).** Today the snapshot's element index is **initial-fold only** and the README isn't separately extracted (it's inside full-body `visible_text`). For episodes, capture builds: (a) a **clean README extraction** (`article.markdown-body` innerText — port `build_readme_context`), and (b) a **full-page, document-ordered element/outline map** (headings, install/code blocks, key links, badges) with section grouping + vertical position — not just the fold. The LLM authors against this ordered map, so it narrates top-to-bottom and the camera glides down naturally. Also: actually **pass raised `ScoutLimits`** (12k chars / 24 headings) — Landmine #4.
5. **Grounder — light backward-jump guard, no nearness graph.** Cues fire in spoken order (= page order, because the roast arc and README are both top-to-bottom). The grounder sanity-checks cue targets by captured position and smooths the occasional backward jump (smooth `scrollIntoView` absorbs distance). Every cue is still re-validated against the snapshot or **degraded** (shortest-unique ≤12-word span → section anchor → ambient drift → skip). Uniqueness is **section-scoped** (Landmine #3).
6. **Score — one LLM judgment, spoken on big reveals.** The author's single call emits `verdict {score 0-100, line}`. Normally the number is hidden (flavor label on air); on a dramatic verdict the host **may** speak it, and the **same** number is written to `verdicts.sqlite` + the leaderboard — never a second scoring pass. (Calibration ladder per section H keeps the curve harsh + consistent.)
7. **Chat-driven from day one.** The first build wires the chat queue **end-to-end**. The reader (`chat_request_queue.py`), the loop methods (`_maybe_dequeue_chat_request` / `_build_chat_ack_scene`), and `chat_ingester/` are on `dev`, **but the runner does not pass `chat_queue` to `AutonomousLoop` on either branch, and the OBS overlays + endpoint exist only on `episode-system-archive`.** So: **cherry-pick the runner wiring + the overlays** (see below). Chat repo → full episode; submitter threaded into the verdict; scout repos are filler only.
8. **Capture scope v1 = repo front page only.** One snapshot of the repo root (full README + ordered outline + links + file tree + activity). Multi-page (docs/examples/demo) is a later phase.
9. **Episode scenes inherit the safety stack.** Route grounded scenes through the director's existing safety validation (host-lock, selector-shape, banned-narration, README-first) — with the viewport-scroll-last rule relaxed for this path. Reuse safety; don't reimplement it.

## Cherry-pick map (from `episode-system-archive` — operator wants the queue brought over)

**TAKE (verified present on the branch):**
- `showrunner/showrunner/episode_grounding.py` — the grounder kernel: `_shortest_unique_span` (overlapping-count, Landmine #3), `_ground_receipt`, `_scroll_to_anchor_cue` (value=selector, Landmine #2), `_validate_and_fix_chunk`, `_derive_dependency`, `ground_storyboard`, `under_grounded`.
- `showrunner/showrunner/episode_storyboard.py` — `parse_storyboard` (fence-strip) + `build_readme_context` (+ the 12k/24 constants). **Do NOT copy its `STORYBOARD_SYSTEM_PROMPT = header + full STABLE_SYSTEM_PROMPT`** — slice **SHOW_VOICE** instead (section H); reusing the whole prompt was the v1 storyboard bug.
- `showrunner/showrunner/episode_compiler.py` — `make_bridge_chunk` (breather) + the capture→author→ground flow shape.
- `showrunner/showrunner/show_ledger.py` — the `ShowLedger`/`EpisodeSummary` memory shape (Component 7).
- **The chat queue overlays + endpoint + runner wiring** (operator priority): `stream_orchestrator/stream_orchestrator/queue.html`, `ticker.html`, `producer_queue.py`, and the `http_server.py` additions (`_read_chat_queue_overlay`, the `/overlay/chat_queue` + queue/ticker HTML routes), plus the `run_autonomous_loop.py` flag + `ChatRequestQueue` construction that passes `chat_queue=` into `AutonomousLoop`. **None of these are on `dev`.**
- `showrunner/tests/test_episode_grounding.py`, `test_episode_storyboard.py`, `test_show_ledger.py`, and the queue-overlay tests — port the relevant assertions.

**LEAVE (the over-built reconciliation/lease layer the design already drops):** `episode_manager.py`, `episode_queue.py`, `episode_reconcile.py`, `episode_lease.py`.

## Revised first-build order (supersedes section F where it conflicts)

1. **Rich capture** — clean README extraction + full-page **document-ordered** outline/element map; raised `ScoutLimits` actually passed through `snapshot(*, limits=)`.
2. **Episode author** — 1 call; SHOW_VOICE slice (not the full reactive prompt) + calibration ladder + `verdict {score, line}`; tolerant fence-strip parse.
3. **Grounder** — point-first auto-scroll-to-center cues + backward-jump guard + section-scoped uniqueness/degradation + `compile_segment`; **route through director safety** (scroll-last relaxed). Fix the 3 stale director tests here.
4. **Scene queue + push through the reactive runtime** + URL-match divergence guard + `CommitQueue.discard(segment_id)` (Landmine #6).
5. **Chat from day one** — cherry-pick runner wiring + overlays; chat repo → episode; submitter threaded; scout = filler.
6. **Memory** — `RepoRoastState` coverage + episode summaries fed into the author.
7. **Verdict persistence** — `verdicts.sqlite` + fail-safe `/overlay/leaderboard`; spoken-on-reveal number ties to the stored number.

