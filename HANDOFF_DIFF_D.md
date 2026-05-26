# HANDOFF — Diff D (content novelty / show-state memory)

Generated 2026-05-26 from a long working session. Compact-then-resume in a fresh chat. This file captures everything an agent picking up the work needs.

---

## 0. The 30-second context

**Repo**: `live-streamer` at `/Users/ularkimsanov/Desktop/live-streamer/`. A 24/7 Twitch-style stream where a HeyGen photo-avatar narrates a *live* browser show: Playwright drives a real visible Chrome window through navigate/click/scroll/highlight; HeyGen emits per-word timestamps; a sync layer fires browser cues at the wall-clock moment the avatar says the anchor word. OBS composites the Playwright window (main scene) + avatar (corner) + captions (lower-third) into one stream.

**Three Python packages**:
- `stream_orchestrator/` (M1) — owns HeyGen session lifecycle + `/producer/*` HTTP contract + four OBS browser sources (`/`, `/captions`, `/activity`, `/debug`). Port 8765.
- `showrunner/` — the content brain. LLM plans scenes (narration + cues), Playwright performs them, just-in-time push to M1.
- `script_producer/` — legacy minimal slice. Only `word_tracker.py`, `markers.py`, `cues.py` survive. Imported by showrunner via `sys.path` hack.

**Operator UX**: shell scripts in `scripts/` (00-stop, 01-login-browser-profile, 02-start-avatar M1, 03-run-autonomous-show showrunner, 04-open-local-views).

**The deepest architectural analysis** of the system is in `/Users/ularkimsanov/.claude/plans/can-you-please-analyze-polymorphic-hopper.md` — Parts 1–6 cover the full system, the sync model (3 clocks / 1 anchor), the buffer policy, the cue vocabulary, and the gap analysis from before any of the work in this session was done.

---

## 1. What's already been shipped in this session

### Diff A — content/pacing/safety (single commit)
1. `wrapper.html` tier-3 watchdog reattach **removed** (it was resetting `video.currentTime → 0` on stalls and destroying anchor math). Added `wrapper.stall_alarm` POST to `/debug/showrunner_event` after 30s of `hold` state.
2. **45 s push gate** mirrored across all 5 layers (buffer_policy, autonomous_loop, producer_client, runtime, http_server) + `MAX_IN_FLIGHT_SCENES` default 2 → 3 in `scripts/03-run-autonomous-show.sh`.
3. **Scroll-as-final-visual-cue** enforced in `browser_director.compile_authored_scene`. Only `wait`/`wander` may follow a scroll. Same rule applied to `scroll_to_anchor` later in Diff C.
4. **Persona few-shot mini-scenes** (8 examples) added to `STABLE_SYSTEM_PROMPT` in `llm_scene_planner.py`. Plus a "Patterns to avoid (do NOT do this)" anti-example block.
5. **Loosened literal `"Repair note:"` mandate** in prompt + repair templates. Validator `_has_repair_or_polish_note` removed entirely.

### Diff B (original — browser launch / infra hygiene)
1. Removed `--no-sandbox` from Chromium launch args (desktop, not Linux-CI).
2. Added four long-running window flags: `--disable-background-timer-throttling`, `--disable-renderer-backgrounding`, `--disable-backgrounding-occluded-windows`, `--disable-features=CalculateNativeWinOcclusion` (the last is macOS-specific; prevents JS throttling when OBS Window Capture is the only viewer).
3. Default viewport baked to **1920×1080** in `BrowserExecutorConfig` (matches what `--layout-preset obs-1080p` already passes).
4. **Anthropic prompt caching was already wired correctly** at `llm_scene_planner.py:530` — `system=[{"type":"text","text":system,"cache_control":{"type":"ephemeral"}}]`. I had missed this in my initial Day-0 inventory.

### M1 shutdown lifecycle fix (separate diff, requested mid-thread as "Diff B" by the user — terminology was confused)
**Bug**: Ctrl-C during HeyGen bootstrap (`status=pending`, no HLS yet) left server-side sessions orphaned because `_teardown_current` was bypassed by the CancelledError flowing out of `run()`.

**Fix in [`stream_orchestrator/stream_orchestrator/supervisor.py`](stream_orchestrator/stream_orchestrator/supervisor.py)**:
- `run()` now has `try/finally` that calls a new `_safe_teardown_current(end_reason="supervisor_cancelled" | "supervisor_exit")` helper.
- `_safe_teardown_current` uses `asyncio.shield(asyncio.wait_for(teardown_task, timeout=15s))` so the HeyGen `/cancel` HTTP request lands even when outer cancellation is firing.
- `_teardown_current` now branches: **pending session** (`last_status != "streaming"` OR `hls_url is None`) goes straight to `/cancel`. **Streaming session** keeps existing `final=true` then `/cancel` fallback.
- Logs added: `supervisor.teardown_shielded_abandoned`, `supervisor.teardown_shielded_timeout`, `supervisor.teardown_shielded_unhandled`. Existing `teardown_cancel_sent` log now carries `session_was_pending` + `last_status` for diagnosis.
- New constant: `_TEARDOWN_HARD_DEADLINE_SEC = 15.0`.
- Two new tests in [`tests/test_supervisor_recovery.py`](stream_orchestrator/tests/test_supervisor_recovery.py): `test_teardown_pending_session_skips_final_and_cancels_directly` and `test_cancellation_during_bootstrap_still_cancels_heygen_session`.

### Boundary-bug fix (mentor caught — I had misdiagnosed it twice)
**Bug**: HeyGen TTS can emit a single word token straddling two segments — e.g. seg N ends with `... later.` and seg N+1 starts with `'Graphs...`; TTS emits one token `later.'Graphs`. `word_tracker._advance_cursor` was splitting this into sub-tokens but routing ALL of them to the segment active at function-entry time. The `Graphs` sub-token got consumed against seg N's char_cursor; by the time seg N+1 was promoted, its prefix-gate was already past `Graphs`. Prefix never confirmed → segment timed out 45 s later → all of seg N+1's markers dropped silently. This was the root cause of "cues stop firing after segment 2-3" the user observed.

**Fixes**:
1. [`script_producer/script_producer/word_tracker.py`](script_producer/script_producer/word_tracker.py) `_advance_cursor` now **promotes between sub-tokens** — re-checks `_segment_tracking_complete(active)` before routing each sub-token. White-box test path (no `self._active`) keeps single-segment semantics via `tracker_managed = self._active is seg` check.
2. [`stream_orchestrator/stream_orchestrator/http_server.py:604`](stream_orchestrator/stream_orchestrator/http_server.py#L604) `/producer/push_segment` **prepends a single space** to the wire script when sending to HeyGen (`session.append_text`). Marker char_offsets unaffected (showrunner tracks against its own per-segment script).
3. Regression test: `test_glued_boundary_token_promotes_between_sub_tokens` in [`tests/test_word_tracker_timing.py`](script_producer/tests/test_word_tracker_timing.py). **Verified the test catches the bug** by `git stash`-reverting just the word_tracker fix — test fails with `seg-2 cue did not fire (boundary bug); fired=[('seg-1', 'seg1-cue')]`.

### Auto-archive of `logs/live-run/`
[`scripts/02-start-avatar.sh`](scripts/02-start-avatar.sh) now rotates any existing `logs/live-run/` to `logs/live-run-archived-YYYYMMDD-HHMMSS/` and creates a fresh dir before M1 boots. No manual `mv` command needed before each run.

### Diff C — GitHub Repo Reader (the big architectural piece)
Per mentor's "make repair loops rare by giving LLM enumerated valid options" directive.

**Data model** (in [`browser_director.py`](showrunner/showrunner/browser_director.py)):
- `RepoAnchor(id, kind, label, selector)` — `kind ∈ {readme_heading, about_description, homepage_link, readme_root}`.
- `RepoMap(owner, name, about, homepage_url, anchors)` — added as optional field on `PageSnapshot`.

**Scout extraction** ([`browser_scout.py`](showrunner/showrunner/browser_scout.py) `_safe_repo_map`):
- URL match: `^https?://github\.com/{owner}/{name}` excluding `_GITHUB_NON_REPO_OWNERS` like `settings`, `marketplace`, `trending`, etc.
- Single `page.evaluate` extracts: About blurb (`div.f4.my-3`), homepage link (the nofollow link in the About sidebar), README headings (h1/h2/h3 inside `article.markdown-body` in document order, capped at 12), README root selector.
- Anchor IDs are deterministic: `about-description`, `homepage-link`, `readme-root`, `readme-heading-01`, `readme-heading-02`, ….

**New cue op** in [`cues.py`](showrunner/showrunner/cues.py):
- `scroll_to_anchor` — `target` is an anchor id from `repo_map.anchors`.

**Director validation** in `_validate_authored_cue`:
- Rejects `scroll_to_anchor` with no `repo_map` on the snapshot ("pick a different cue op").
- Rejects unknown anchor IDs (error message lists available ones for the repair prompt).
- Treats `scroll_to_anchor` as a scroll for the scroll-as-final-cue rule.

**Selector rewrite** in `_resolve_authored_cue_target`:
- Director looks up the anchor in `snapshot.repo_map.anchors` and rewrites `cue.value` to the anchor's `selector` (so the executor gets the live-DOM selector, not just the anchor id).
- `cue.target` stays as the anchor id for diagnostics.

**Executor** ([`browser_executor.py`](showrunner/showrunner/browser_executor.py) `_scroll_to_anchor`):
- Reads `cue.value` (the live-DOM selector).
- `locator(selector).first.wait_for(state="attached", timeout=1500)`.
- `el.scrollIntoView({block: 'center', behavior: 'smooth'})`.
- Safe fallback if not found: gentle `scroll down` so the avatar's narration still has visible motion. **Never freezes coordinates.** Mentor was explicit on this.

**Prompt integration** ([`llm_scene_planner.py`](showrunner/showrunner/llm_scene_planner.py)):
- `repo_map` payload added to user message when snapshot has one. LLM sees `anchors: [{id, kind, label}]` + a `usage` note: *"the cue target MUST be one of the `id` values listed above — anything else is rejected before the avatar speaks."*
- System prompt section under "GitHub repo review discipline" explains the new op with an example.

**Repair attempts 3 → 1** (mentor's "stop the 18s LLM thinking" directive). `plan_next_scene` loop now `range(2)` (initial + 1 repair). Repair templates updated to drop the "literal phrase required" language.

**Observability fields** added on `ScenePlannerResult`:
- `scene_attempt_count` (1 if first response valid, 2 if one repair needed)
- `repair_reasons` (tuple of validator messages from failed attempts)

And on `AutonomousLoopState`: `last_time_waiting_for_runway_sec`.

### Observability bridge wire-up (fix from this session — wasn't in code yet)
Added `on_debug_event: Callable[[str, dict], None] | None` parameter to `AutonomousLoop.__init__`. Helper `_emit_debug(kind, payload)` posts to it best-effort (never lets observability break the show). Emits at three points: `scene_planned`, `scene_pushed`, `planning_blocked`. In [`run_autonomous_loop.py:557`](showrunner/tools/run_autonomous_loop.py#L557), wired to `debug_sink.post_nowait(kind, payload)` so the events flow → M1 `/debug/showrunner_event` → `trace_live_e2e`'s `showrunner_debug` timeline entries. **First run still won't show these populated** because the bridge wasn't wired during the run we just analyzed; next run will.

---

## 2. Test counts (as of this handoff)

```
cd showrunner       && uv run pytest -q   → 237 passed
cd stream_orchestrator && uv run pytest -q → 138 passed
cd script_producer  && uv run pytest -q   → 47 passed
```

All three green.

---

## 3. What the latest run (2026-05-26 ~02:57 PT) actually showed

**Live-run artifacts**: `logs/live-run/` with `avatar.log` (M1), `showrunner.log` (showrunner stdout, tee'd), `media.jsonl` (HLS player health from `measure_media_playback`), `trace/summary.json` + `trace/timeline.jsonl` (the `trace_live_e2e` recorder).

**Cadence — massive improvement (Diff C working)**:

| Metric | Pre-Diff-C run | Post-Diff-C run |
|---|---|---|
| Pushes | 5 | **11** |
| Cues fired | 8 | **17** |
| Browser errors | 0 | 0 |
| `runway.min` | **−82.1 s** | **+21.3 s** |
| `runway.mean` | 27.6 s | 48.4 s |
| HLS stalls (max) | 16.7 s | 9.5 s |
| Reset count (anchor) | 0 | 0 |
| LLM calls / push | ~3.0 | **2.0** |
| Pushes with 1 LLM attempt | unknown | **9 of 11 (82 %)** |
| Words spoken | 346 | 584 |
| `scroll_to_anchor` used | N/A | **2 (works correctly)** |

**Repair-loop latency is solved.** Runway stayed positive the entire run. Mentor's prediction was right.

### BUT — content repetition is the new headline problem (the user caught this; I had missed it)

The LLM produced near-verbatim duplicate narration multiple times:

- **Scenes 2 & 3 (5s apart, same Quick Start anchor)**:
  - Scene 2: *"...About blurb says 'graphs that teach' — solid framing. Now let me see if the Quick Start actually delivers a first command or just a prerequisites essay. One thing I'd add: an expected output snippet so you know the graph built successfully before you go hunting for the dashboard."*
  - Scene 3 (next push): *"The About says 'graphs that teach' — good line. Let's see if the Quick Start delivers a first command or just a prerequisites wall. One concrete fix: add an expected output snippet so you know the graph built before you go hunting for the dashboard."*

- **Scenes 4, 6, 7 — "other tools show you a hairball" said THREE times across consecutive scenes** with cosmetic word swaps ("genuinely sharp positioning line" / "...statement" / "...statement").

- **Scenes 10, 11, 12 (final ~50 s of the run, which is exactly the window the user flagged)**: "three lines, Claude Code install, copy button" stated three times. Same observation, same repair note about "add expected output / show what success looks like", three scenes in a row.

This is what the user is asking us to fix next. **All the cadence wins don't matter if the show is verbally circular.**

### Other observations from the run

1. **Yellow-tier click cascade**: Cue 6 navigated to `https://understand-anything.com` (the repo's homepage link extracted into `repo_map.homepage_url`). That domain is YELLOW-tier (not in GREEN whitelist). Three subsequent scenes tried to author `click` cues on the new page; director correctly rejected all three with `shot[1] click is only allowed on GREEN-tier pages (projected url is yellow: ...)`. Safe-fallback fired 3×. Not a bug, but a coordination issue: the homepage link as a navigate destination puts the LLM into a state where subsequent clicks are forbidden. Either we promote the homepage to GREEN when extracted from `repo_map`, OR we add an explicit prompt rule "after navigating to a non-GREEN domain, the next scene uses only point/highlight/scroll, no click/type."

2. **Legacy `cue_payload_invalid` warnings** (non-blocking, cosmetic): `script_producer/script_producer/cues.py` has the legacy 7-op ALLOWED_OPS list and doesn't know `scroll_to_anchor`. word_tracker logs `cue_payload_invalid` warnings but markers still fire through the activity SSE channel. 5-minute cleanup: add `scroll_to_anchor` to the legacy ALLOWED_OPS list too.

3. **The new observability fields weren't in this run's trace** because the `on_debug_event` bridge wasn't wired yet. Next run will have them.

---

## 4. The next diff — Diff D (content novelty / show-state memory)

Mentor laid out the full architecture. **Verbatim mentor quote, full**:

> The answer is not one memory. It should be layered, because "remembering what keeps the show coherent" and "remembering a funny callback" are different jobs.
>
> I'd structure it like this:

### 4.1 — Working Scene Memory

Lives only for the current repo/page arc. Purpose: stop repetition and keep the roast moving.

```json
{
  "current_repo": "owner/name",
  "current_phase": "inspect_readme",
  "covered_beats": ["about claim", "homepage hero", "quickstart"],
  "used_critiques": ["missing expected output", "marketing before evidence"],
  "used_phrases": ["graphs that teach", "hairball"],
  "open_questions": ["does demo work?", "are examples real?"],
  "next_pressure": "move to examples or demo; do not mention expected output again"
}
```

This is the **hard control layer**. Claude sees it every turn. Code updates it from spoken scenes and browser actions.

### 4.2 — Show Memory

Lives across the whole stream. Purpose: make the streamer feel like the same person over time.

```json
{
  "running_bits": ["Grandma With Claude Code verdict", "README Wearing A Blazer"],
  "recent_jokes": ["hairball", "investor theater"],
  "chat_callbacks": ["Ular asked for darker roasts", "viewer @x submitted repo y"],
  "long_running_opinions": ["likes copy-paste quickstarts", "hates docs with no expected output"]
}
```

Lets Claude do callbacks without repeating the same joke every 2 minutes. Important: this memory should say both available callbacks **and cooldowns**.

```json
{
  "callback": "Grandma With Claude Code",
  "last_used_scene": 18,
  "cooldown_scenes": 8
}
```

### 4.3 — Chat / Event Queue

This is not memory exactly. It is live pressure.

```json
{
  "pending_chat_mentions": [
    {
      "user": "alex",
      "message": "roast my repo github.com/alex/foo",
      "priority": "repo_submission",
      "acknowledged": false
    }
  ]
}
```

Then the next unsent scene can prepend a short acknowledgement:
> "Alex just dropped a repo in chat. Brave choice. I'll put it on the operating table after this one."

That should not interrupt the current spoken chunk unless priority insertion is added later.

### 4.4 — Persona Memory

Stable, not constantly rewritten. Purpose: style and boundaries.

```json
{
  "voice": "sharp software satirist, amused prosecutor",
  "allowed_targets": ["artifact", "docs", "claims", "architecture", "demo gaps"],
  "forbidden_targets": ["identity", "appearance", "protected traits", "private life"],
  "delivery_preferences": ["specific receipts", "short quotes", "useful repair note"]
}
```

Belongs closer to the system prompt, but the compact version can also be sent as memory.

> **The important architectural change**: do not ask Claude to "remember better" from raw transcript. Have code maintain a compact `ShowState`, and Claude uses it as stage directions.

### 4.5 — Phased roadmap (mentor's exact words)

> No vector DB first. That is the trap. For this streamer, the missing piece is not "semantic search over the past." It is show state: what beat are we on, what has already been said, what jokes are on cooldown, what chat asks are pending.

**Research before implementing**:
- Anthropic: Effective context engineering for AI agents
- Anthropic / Claude cookbook on context engineering, memory, compaction, tool clearing
- OpenAI Agents SDK session memory + context personalization cookbooks
- LangGraph memory docs: short-term vs long-term memory
- Browser-use / Stagehand style context patterns only insofar as they inform page-state payloads

**Then inspect**:
- `showrunner/showrunner/llm_scene_planner.py`
- `showrunner/showrunner/memory.py`
- `showrunner/showrunner/autonomous_loop.py`
- `showrunner/showrunner/browser_scout.py`
- `showrunner/showrunner/browser_director.py`
- `showrunner/showrunner/safe_fallback.py`
- Latest run logs/traces with actual spoken scene text

#### Phase 1: `RepoRoastState`, no vector DB

Create a compact deterministic state object for the current repo arc:
- `current_repo`
- `current_page_kind`: repo_root / readme / homepage / docs / issues / search / etc
- `phase`: claim / install / examples / demo / docs / activity / verdict
- `covered_beats`
- `used_critiques`
- `used_phrases`
- `running_verdict`
- `open_questions`
- `next_candidate_beats`
- `forbidden_next_beats`
- `callback_cooldowns`
- `pending_chat_mentions`

Update it from committed/spoken segment text and browser actions. Send it to Claude every scene as structured JSON. **This replaces vague memory as the main continuity source.**

#### Phase 2: Anti-repeat validator

Before a scene is accepted, compare new narration against last 3-5 spoken scenes:
- repeated quoted phrases
- repeated critique labels
- high n-gram overlap
- same beat repeated without new evidence

Reject once with a repair prompt: choose a new beat or move camera to new evidence. **Keep max one repair.**

#### Phase 3: Repo roast director

Make repo review a flexible menu, not a fixed railroad:
- allowed beats: About claim, README overview, install, quickstart, examples, demo/homepage, docs, issues/activity, final verdict
- require movement after N scenes on same beat/page area
- prefer uncovered beats
- do not force same order for every repo

#### Phase 4: Chat queue / callback memory

Add pending chat repo submissions and lightweight acknowledgements:
- acknowledge soon
- do not interrupt currently spoken chunk
- insert short acknowledgement before next unsent chunk when appropriate
- track recurring bits with cooldowns

#### Phase 5: Only then evaluate vector memory

Use vector DB only for optional long-run recall:
- old stream callbacks
- known viewer preferences
- previously roasted repos
- recurring jokes with cooldown history

**Not for current repo navigation or anti-repeat. That must stay deterministic.**

> **Why this order**: Anthropic and OpenAI both frame modern agents as context engineering, not "dump more history into the prompt." OpenAI's session-memory cookbook emphasizes trimming/compression; Anthropic talks about structured note-taking outside the context window; LangGraph separates short-term state from long-term memory. So the correct first move is a small structured state machine plus anti-repeat gate, not embeddings.
>
> **My strongest opinion**: vector DB is Phase 5, not Phase 1. If Claude Code starts with embeddings, stop it. That would make the system more impressive-looking and less controllable.

---

## 5. Concrete file map for Diff D

When picking up, read these in order:

1. **The trace data** that proves the repetition problem:
   - `logs/live-run/trace/summary.json` — high-level
   - `logs/live-run/trace/timeline.jsonl` — full event stream; extract `showrunner_debug` → `llm_response` entries with `phase=scene` and dump every `authored_shots[i].narration`. Look at scenes 2-3, 4/6/7, 10-12 specifically.

2. **The current memory module** (will be heavily refactored):
   - [`showrunner/showrunner/memory.py`](showrunner/showrunner/memory.py) — `PromptMemory` with `current_state`, `recent_summary`, `long_summary`, `durable_rules`. Plus `compact_memory(event_log, scenes_window=...)`. This is soft narrative summary, not the hard state mentor wants.

3. **Where memory plugs into the planner**:
   - [`showrunner/showrunner/llm_scene_planner.py`](showrunner/showrunner/llm_scene_planner.py) — search for `PromptMemory` and `memory_rendered`. The user-message builder `_render_user_turn_text` includes `"memory": memory_rendered`. That's the injection point for the new `ShowState`.

4. **Where the autonomous loop maintains memory**:
   - [`showrunner/showrunner/autonomous_loop.py`](showrunner/showrunner/autonomous_loop.py) — search for `_latest_memory` and `compact_memory`. The loop refreshes memory every `memory_compact_every_n_scenes` (default 3).

5. **The event log** (where committed/spoken segments are recorded):
   - [`showrunner/showrunner/event_log.py`](showrunner/showrunner/event_log.py) + [`segment_plan.py`](showrunner/showrunner/segment_plan.py) for SegmentPlan / compiled segments. Spoken-segment events are how mentor's "code updates state from spoken scenes" would be wired.

6. **The browser scout — for `current_page_kind` detection**:
   - [`showrunner/showrunner/browser_scout.py`](showrunner/showrunner/browser_scout.py) `_safe_repo_map` already detects GitHub repo URLs. Extend it to classify `current_page_kind` (repo_root / readme.md / docs / examples / homepage / external).

7. **Director's validation flow** (for the anti-repeat validator):
   - [`showrunner/showrunner/browser_director.py`](showrunner/showrunner/browser_director.py) — `build_scene` → `_validate_authored_cue`. Add a new validator method that compares new narration's bigrams/trigrams against the last 3 scenes' narration and raises `BrowserSceneError` (which the existing repair loop catches).

8. **The system prompt** (for adding ShowState explanation):
   - [`showrunner/showrunner/llm_scene_planner.py:66+`](showrunner/showrunner/llm_scene_planner.py#L66) — `STABLE_SYSTEM_PROMPT`. Add a section explaining `repo_roast_state` is structured stage directions, not narrative.

---

## 6. Open architectural decisions to be aware of

1. **`PromptMemory` vs `RepoRoastState`**: do we keep `PromptMemory` as-is and add `RepoRoastState` as a *separate* payload? Or merge them? Mentor's structure has 4 distinct layers (Working Scene / Show / Chat / Persona). My read: each is its own dataclass/payload, all visible in the user message under separate keys. `PromptMemory` keeps its role as a soft narrative summary for continuity that doesn't fit Working Scene state.

2. **How is `used_phrases` populated?** Two paths:
   - (a) Code-side extraction from the compiled segment after `SEGMENT_SPEAKING`/`SEGMENT_COMPLETED` events — n-gram or noun-phrase extraction. Deterministic.
   - (b) Ask Claude to declare them at the end of each scene as a structured output field. Cheaper but trust issue.
   I lean (a) — mentor said *"code maintains compact ShowState."*

3. **Anti-repeat validator threshold**: at what Jaccard / n-gram overlap do we reject? Suggest start at 40% bigram overlap with last 3 scenes as the rejection bar; tune from real-run data. Need to handle false-positives for legitimate continuation ("the install is...").

4. **The yellow-tier click cascade**: separate from Diff D, but worth a small fix. Either promote `repo_map.homepage_url` to GREEN tier OR add prompt rule "after navigating to a non-GREEN domain, no click/type". The latter is cheaper.

5. **Page-changing cues blocking preplanning** (mentor flagged this earlier as a real architectural constraint, not a bug — `_scene_blocks_preplanning` returns True for navigate/click handoffs). This isn't being changed in Diff D but is relevant context: the planner can't pre-plan past a page change, which means after a navigate cue the next plan waits for the new page snapshot.

6. **Memory injection size**: keep the new ShowState payload tight. The Anthropic prompt cache is already wired (Diff B) for the system prompt; user-message contents are NOT cached (they change every turn). Every byte added to ShowState costs per-call. Aim for <1 KB rendered.

---

## 7. How to run things

### Test suites
```bash
cd /Users/ularkimsanov/Desktop/live-streamer
cd showrunner          && uv run pytest -q      # 237 passing
cd ../stream_orchestrator && uv run pytest -q   # 138 passing
cd ../script_producer  && uv run pytest -q      # 47 passing
```

### Capture a live trace (4-terminal sequence)

`scripts/02-start-avatar.sh` auto-archives `logs/live-run/` and recreates it before M1 boots. No manual `mv` needed.

**Terminal 1 — M1** (wait for `supervisor.session_ready` before continuing):
```bash
scripts/02-start-avatar.sh 2>&1 | tee logs/live-run/avatar.log
```

**Terminal 3 — trace recorder** (after T1's session_ready):
```bash
cd showrunner && uv run python -m tools.trace_live_e2e \
  --duration-sec 900 --include-word-text \
  --out-dir ../logs/live-run/trace \
  2>&1 | tee ../logs/live-run/trace.log
```

**Terminal 4 — media-monitor** (after T1's session_ready):
```bash
cd showrunner && uv run python -m tools.measure_media_playback \
  --duration-sec 900 \
  --url 'http://127.0.0.1:8765/?debug=1&clock=off&player_id=media-monitor' \
  --out-jsonl ../logs/live-run/media.jsonl \
  --summary ../logs/live-run/media-summary.json \
  2>&1 | tee ../logs/live-run/media.log
```

**Terminal 2 — showrunner** (last; `--native-viewport` is for laptop screens, drop on Mac Mini):
```bash
SHOWRUNNER_MAX_SCENES=0 SHOWRUNNER_TIMEOUT_SEC=900 \
  scripts/03-run-autonomous-show.sh --native-viewport \
  2>&1 | tee logs/live-run/showrunner.log
```

### Read narration from a trace
```python
import json
from pathlib import Path
events = [json.loads(l) for l in Path("logs/live-run/trace/timeline.jsonl").read_text().splitlines() if l.strip()]
for e in events:
    if e.get("kind") != "showrunner_debug": continue
    inner = e.get("payload", {})
    if inner.get("kind") != "llm_response": continue
    p = inner.get("payload", {})
    if p.get("phase") != "scene": continue
    raw = p.get("raw_response", "")
    try:
        parsed = json.loads(raw)
        for shot in parsed.get("authored_shots", []) or []:
            print(shot.get("narration"))
    except: pass
```

---

## 8. User's environment + constraints

- **User**: HeyGen employee (`ular.kimsanov@heygen.com`). Can configure HeyGen quotas directly. Confirmed earlier in thread.
- **Session limits**: BOTH idle AND `max_session_time_sec` are unlimited. The hourly rotation problem (P5 from older docs) is DEAD — sessions can run for days.
- **Target hardware**: Mac Mini M4 / M4 Pro / Studio. No resource constraint. Memory/CPU not a bottleneck.
- **OBS**: installed locally. Operator-managed (per current architecture). User is open to either babysitting OBS or wiring `obs-websocket` heartbeat later (deferred).
- **The "current state" of the show**: avatar narrates over a visible Playwright Chrome window the user watches. The sync layer (anchor / word-tracker / cue fire) is working correctly per traces.
- **Mentor**: external, very technical, sends thoughtful directives via the user. Strongly opinionated against speculative complexity (vector DBs, parallel planning) before solving the actual problem. Reads code AND traces, often catches things I miss.

---

## 9. Known issues remaining (not Diff D, parking for after)

1. **Yellow-tier click cascade** — when LLM navigates to a yellow-tier homepage from `repo_map.homepage_url`, subsequent click attempts get rejected. Three safe-fallback fires in the latest run. Fix: either promote homepage to GREEN when explicitly listed in `repo_map`, OR prompt rule "after navigating to non-GREEN, no click/type."
2. **`script_producer/cues.py` doesn't know `scroll_to_anchor`** — generates non-blocking `word_tracker.cue_payload_invalid` warnings. 5-minute cleanup.
3. **`_scene_blocks_preplanning` is correct but bottlenecks page-changing arcs** — the planner can't pre-plan past navigate/click handoffs because the next snapshot doesn't exist yet. Mentor confirmed this is architecturally correct, not a bug; the fix would be deeper (e.g., speculative pre-snapshot via a hidden preflight browser). Defer.
4. **HLS stalls still ~5-10 s typical** during scrolls (down from 16-20 s pre-Diff-A). Player-side, hard for us to control directly without HeyGen-side changes.
5. **Anthropic prompt caching** already wired correctly — verified in this session. Don't waste time re-wiring it.

---

## 10. Plan file from this thread

A separate, much longer architectural analysis lives at:

```
/Users/ularkimsanov/.claude/plans/can-you-please-analyze-polymorphic-hopper.md
```

It has Parts 1–6 covering:
- Part 1: Full architectural analysis (the system from 0)
- Part 2: The 24/7 readiness gap
- Part 3: Original code review of an earlier set of working-tree changes (now stale; those changes were reverted)
- Part 4: Re-scoped 24/7 plan after user clarified unlimited-session + Mac M4 + OBS
- Part 5: Diff A spec (now shipped)
- Part 6: Various older threads

It's long. Reference it for the deep system context, not the immediate work.

---

## 11. What to do next (the literal next action)

Pick up Diff D. Phase 1 first (RepoRoastState), then Phase 2 (anti-repeat validator). Do not skip ahead to vector DB; mentor was explicit ("If Claude Code starts with embeddings, stop it").

Start by:
1. Reading the spoken-narration repetition pattern in `logs/live-run/trace/timeline.jsonl` so you internalize the actual quality problem.
2. Reading `showrunner/showrunner/memory.py` to understand what's there now.
3. Reading `showrunner/showrunner/llm_scene_planner.py` `_render_user_turn_text` for the injection point.
4. Designing the `RepoRoastState` dataclass + the code that updates it from `SEGMENT_SPEAKING`/`SEGMENT_COMPLETED` events.
5. Wiring it into the user-message payload alongside (not replacing) `PromptMemory`.
6. Adding the anti-repeat validator in `browser_director.py` as a new method called from `compile_authored_scene`.
7. Writing tests for the state-update logic and the validator.
8. Running suites green.
9. Asking user to capture another live trace.

Good luck.
