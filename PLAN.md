# Live Streamer Plan

Last updated: 2026-05-28

## Current state (2026-05-28)

The original 2026-05-25 verdict below (HLS continuity, pusher deadlock, planner targets) was resolved across the episode v2 + §7+§8 work that shipped. See [CHANGELOG.md § 2026-05-28](CHANGELOG.md) for the full landed list. Live verification of the freeze fix (transition-flag lifecycle + safety timeout) is still pending — needs ≥1 trending-fallback episode without a `episode_url_diverged dropped=N` event.

**Active priority queue:**

1. **Plan 9 — chat-pulse + @-mentions** (spec written, no code). Spec at [docs/superpowers/specs/2026-05-28-chat-pulse-and-mentions-design.md](docs/superpowers/specs/2026-05-28-chat-pulse-and-mentions-design.md). Estimated ~600 LoC across 7 new files. Lets the LLM react to non-URL chat (emoji, hype, questions) and answer @-mentions.
2. **Live verification of Plan 8 + transition-flag fix** — restart the show, watch for `show_ledger.hydrated count=N` at boot, watch for `autonomous_loop.episode_transitions_cleared` after each pick, confirm no `episode_url_diverged` events under normal flow.
3. **word_tracker.prefix_timeout root-cause** — showrunner-side mitigations (early-anchor navigate, hydrated ledger) reduce blast radius. Deeper fix is in `script_producer/word_tracker.py` (legacy M2 territory).
4. **OBS heartbeat unification with `showrunner.notify`** — documented in `.env.example` (point both webhook envs at same URL); real refactor adds a package dep to a standalone script.
5. **First live Twitch soak** — set the 4 Twitch env vars + `SHOWRUNNER_EPISODE_MODE=true` + `CHAT_QUEUE_DB=state/chat_queue.sqlite`, then start `scripts/05-run-chat-ingester.sh` alongside `scripts/03-run-autonomous-show.sh`. Test bypass: `sqlite3 state/chat_queue.sqlite "INSERT INTO chat_requests ..."` per [showrunner/DEMO_RUNBOOK.md § Smoke without Twitch](showrunner/DEMO_RUNBOOK.md).

**Current test baseline:** showrunner 896, stream_orchestrator 167, chat_ingester 87, script_producer 47. Total 1,197.

⚠️ **The verdict and historical content below is from 2026-05-25.** It documented the pre-Episode-v2 state. Most of the listed blockers were resolved by the episode v2 + §7+§8 work that shipped since. Trust the "Current state" section above for what's actually open.

---

## Verdict (2026-05-25, historical)

## Verdict

This demo is feasible, but it is not currently "fully autonomous and rock solid." The codebase proves the core sync idea in fake/local smokes and short real runs: HeyGen word timestamps plus a browser playback clock can fire browser cues on the same visible player timeline. The latest real dedicated-queue trace shows the player-clock runway fix works during stale media, but the HLS player can still have long flat runs and can jump backward after teardown. We now reject large backward player-clock jumps, but media continuity still needs soak validation.

Update from the HeyGen dev conversation: this space is now on a dedicated realtime queue. It is not truly unlimited idle; the current contract is "30-minute kill if no audio comes in." There is only one host, so every restart must explicitly release the current stream. Normal cleanup is `final=true`, then `/cancel` if the session still reports `streaming` after a short grace window. Runway is now the only active showrunner push gate.

Current working state:

- Real headed Chrome browser control works locally: navigate, scroll, click, type, native/overlay highlight, visible cursor, cursor-shape changes, and viewport screenshots have passed matrix/fake smokes.
- LLM autonomy partially works: default planning is scout -> spoken timed handoff -> observe -> author, with history, prompt-cache-friendly stable system prompt, screenshot/text page state, and overlong-scene repair.
- Browser cues are not proven rock-solid end-to-end on the dedicated queue because `video.currentTime` has stalled/reset in real runs. Marker firing now waits on the player clock only; it no longer uses fixed wall-clock fallback paths.
- Avatar continuity is not proven rock-solid. The latest dedicated-queue media samples were not continuous and showed large stalls/resets. Do not tune responsiveness lower until this is fixed or explained by HeyGen.
- The debug UI now shows M1 timing, pushed HeyGen text/markers, word stream, cue-fire stream, sanitized Claude requests, raw Claude responses, and browser executor outcomes.
- `showrunner/tools/trace_live_e2e.py` is now the black-box recorder for real E2E runs. It produces a JSONL timeline plus summary for runway source, player-clock age, flat media runs, backward resets, cue/browser lag, LLM latency, pushes, words, and errors.
- Current pacing baseline: ~45s seed, 17-20s scenes, 30s runway push gate, up to two in-flight pushed scenes, with unresolved page-changing handoffs blocking additional pushes until the visible browser actually moves.

The current blockers are narrower and fixable:

1. HLS media continuity: `video.currentTime` must be monotonic enough for a single realtime session. The latest trace found `9` flat media runs over `1s` and one post-show backward reset from about `123.79s` to `4.13s`.
2. Startup first-content latency: the first real push previously reached M1 with negative runway. Config now uses a single ~45s seed and a 30s push gate, so the first planner call still gets about 15s before the next text is allowed through. This still needs real validation.
3. Planner/browser target hardening is implemented offline: authored planner target is now `42-49` words, 50+ word scenes get repair attempts, and invisible `text=...` targets are rejected when the viewport snapshot has elements. The next real E2E must confirm this removes the `text=clangd-lsp` class of failures in the live loop.
4. Layout: fixed OBS page viewport is now the default for headed live tools and the layout probe confirmed `1920x1080` screenshots. The next real E2E should still include the layout fields in the final JSON for operator confidence.
5. External-producer `idle_timeout` must remain recoverable as lifecycle cleanup, because the dedicated queue still has a 30-minute no-audio kill.
6. Primary planner fallback still needs live-loop inspection. Offline real-page Claude evals are now much better (`10/10` valid turns, `20/20` executed browser cues), but the next real HeyGen loop should confirm those planner improvements reduce fallback frequency under actual runway pressure.
7. Character quality is improved but not final. The current prompt produces evidence-first streamer narration, but the next quality jump should come from a scored transcript/few-shot pass rather than broad extra style instructions. A measured anti-static prompt experiment failed `2/10` real eval turns and was reverted.

The v1 should be a constrained real-browser streamer: a headed Google Chrome window browses public pages, explains what is visible, highlights and scrolls in sync with speech, and occasionally reacts to chat or submitted links when the speaking ETA is still fresh. The local dashboard/demo surface is smoke-test-only, not the viewer experience.

## HeyGen PR #37607 Local Review

The copied reference update is present under `api_references/`. `gh pr view` can access the PR and reports it merged:

- PR: `heygen-com/experiment-framework#37607`
- Title: `feat(avatar-realtime): dedicated queue, configurable idle, cancel API + consolidated Nacos config`
- Head branch: `avatar-realtime-dedicated-queue-and-abort`

What changed:

- New server-side runtime config: `avatar_realtime_runtime_config`.
  - Fields: `max_session_time_sec`, `idle_timeout_sec`, `use_dedicated_queue`, `max_concurrent_per_space`.
  - Resolution: per-field `spaces > tiers > default > hardcoded`.
  - Default `idle_timeout_sec` remains 30 unless HeyGen config raises it for our account/space.
  - A value around `86400` is the documented "effectively disabled for a day" shape.
- New hard-abort endpoint: `POST /v3/avatar-realtime/{stream_id}/cancel`.
  - It writes the abort sentinel and cancels the Temporal workflow.
  - Use it for cleanup/hard abort, not as the normal end-of-speech path.
- The clean finish path remains `POST /v3/avatar-realtime/{stream_id}/text` with `{"delta":"","final":true}`.
- Dedicated inference queue and per-space concurrency are now server-side runtime knobs.

Implication for our stack:

- There is no new client-side create field for idle timeout or queue choice. HeyGen controls `idle_timeout_sec` and `use_dedicated_queue` server-side for our account/space.
- Current account state: dedicated queue enabled, no-audio kill at 30 minutes, one host.
- If the dedicated queue produces corrupt video or behaves badly, ask HeyGen to set `use_dedicated_queue=false` for this space and fall back to the shared queue.
- Showrunner should use runway as the only active push gate. The old producer-silence force-push path has been removed from the active showrunner loop.
- M1 supports `/cancel`. Teardown now prefers `final=true`, waits briefly for a terminal status, then calls `/cancel` if the session still reports `streaming`, so the dedicated host is released before restart.

Live probe after reviewing PR #37607:

- Command: `STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE=1 uv run python -m stream_orchestrator`
- Result: canary still returned `completed` with `end_reason=idle_timeout`.
- Observed session lifetimes before idle completion: about `36.19s` and `38.37s`.
- Historical conclusion: PR was merged, but this account/space had not yet been configured with longer `idle_timeout_sec`.
- The follow-up config change has now landed as a dedicated-queue setup with a 30-minute no-audio kill, not truly unlimited idle.

Live probe after HeyGen applied the per-space config:

- Command: `uv run python -m tools.probe_idle_timeout --min-survival-sec 90`
- Result: `ok: true`
- Reason: `survived_minimum_without_idle_timeout`
- Session stayed `streaming` with `end_reason: null`.
- Cleanup posted `final=true` successfully.
- Conclusion at that moment: the demo could use runway-only pacing; producer-silence force-push should stay disabled for production runs.

Latest dev update:

- Dedicated queue is enabled for this space.
- The no-audio kill window is 30 minutes, not unlimited.
- First request may be slow.
- There is only one host; restart discipline must be: finish/cancel current stream first, then create a new one.

Probe command for after HeyGen flips the config:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/stream_orchestrator
uv run python -m tools.probe_idle_timeout --min-survival-sec 90
```

Expected before the flip: JSON with `ok: false`, `reason: "idle_timeout"`.
Expected after the flip: JSON with `ok: true`, `reason: "survived_minimum_without_idle_timeout"`.

## Non-goals

- Do not build a fully arbitrary browser agent as v1.
- Do not make the local dashboard/test fixture the activity screen. The stream should show real headed Chrome on real pages.
- Do not promise instant chat response. Treat chat as "soon in the show", not realtime.
- Do not push hours of generated narration into HeyGen. Anything already sent is effectively committed.
- Do not depend on `ai-twitch-streamer` for the architecture. It stays out of scope until this repo is stable.
- Do not copy Poke prompts verbatim. Use them only as product/personality inspiration.

## Runtime Architecture

### M1: `stream_orchestrator`

Owns the HeyGen realtime session, HLS URL, `/words` proxy, and direct text append endpoint.

Important code:

- `stream_orchestrator/stream_orchestrator/http_server.py`
  - `/producer/push_segment` appends text only after checking runway.
  - `/producer/runway` exposes estimated runway and queue/session metadata.
  - `/producer/words` proxies HeyGen word events.
  - `/producer/session_clock` exposes the wrapper video clock anchor.
  - `/debug/state` and `/debug/showrunner_event` expose local operator state: media timing, recent pushes, Claude request/response debug events, and browser executor outcomes.
- `stream_orchestrator/stream_orchestrator/client.py`
  - Supports create/status/text/final plus the new hard-cancel endpoint.
- `stream_orchestrator/stream_orchestrator/supervisor.py`
  - Creates and recovers sessions.
  - Lifecycle behavior: recovers on external-producer `idle_timeout`.
  - Teardown sends `final=true`; if the session does not become terminal quickly, it calls `/cancel` so the dedicated host is released before restart.
- `stream_orchestrator/stream_orchestrator/feeder.py`
  - Placeholder feeder is paused in external producer mode.
  - Bootstrap continuation is disabled by config; the single startup seed is the bridge.

### M2: `showrunner`

Owns content generation, browser execution, buffering, and the main autonomous loop.

Important code:

- `showrunner/showrunner/autonomous_loop.py`
  - Drafts scenes, commits them, waits for HeyGen runway, pushes segments.
  - Current behavior: runway is the only active push gate.
- `showrunner/showrunner/runtime.py`
  - Pushes only when the producer session exists and runway is at/below policy threshold.
- `showrunner/showrunner/browser_executor.py`
  - Local Playwright executor for OBS-visible browsing.
  - This is the right primitive for v1.
- `showrunner/showrunner/browser_targets.py`
  - Resolves snapshot-local `element:N`, `index:N`, and `#N` targets into executable selectors/text.
  - Used by the director for LLM-authored scenes and by the executor for manual/debug cues.
  - Also lets the director identify link-like viewport elements so clicks on `href` / `navigate` targets become final-shot handoffs.
- `showrunner/tools/browser_command_lab.py`
  - Manual headed-Chrome lab for every browser cue and motion knob.
  - Current lab URL when running locally: `http://127.0.0.1:8788/`.
- `showrunner/showrunner/browser_pipeline.py`
  - Consumes marker events and executes browser cues.
  - Mirrors browser action/error outcomes to the M1 debug page when the run tool provides a debug sink.
- `showrunner/showrunner/llm_scene_planner.py`
  - Two-phase planner: scout a safe URL first, then author narration/cues from the observed page.
  - Host prompt now has bounded curiosity, viewport discipline, and the Live Critic Desk character rules.
  - Planner payload now includes viewport element indexes, affordances, geometry, and scroll-state depth so Claude can decide where to scroll/click/type without inventing selectors.
  - Prompt/eval status: five-scenario real-page eval passed `10/10` turns with `20/20` executed cues after the latest prompt/director pass.
  - Raw short-term history is capped to the latest 8 messages by default; compact `PromptMemory` carries longer continuity.
- `showrunner/showrunner/safe_fallback.py`
  - Generic real-run fallback for primary LLM failure.
  - Emits only current-page `wait` and `scroll`, never demo-only selectors or invented page targets.
- `showrunner/showrunner/segment_plan.py`
  - Keeps safe voice-control tags in TTS text but strips them from word-tracking alignment text.

### M3: `script_producer`

Still owns the current word tracking and marker scheduling path.

Important code:

- `script_producer/script_producer/word_tracker.py`
  - Maps segment markers to HeyGen word timestamps.
  - Uses latest video clock anchors and the `A-player` path to avoid stale-anchor drift.
  - Tracks pushed speech as a FIFO so pre-buffered scenes do not overwrite the active segment.
  - Reports active/pending segment abandonment on session swaps so showrunner can fail fast instead of waiting for marker timeout.
- `script_producer/script_producer/cues.py`
  - Current problem: cue schema diverges from `showrunner/showrunner/cues.py`.

## Timing Contract

The sync path should stay simple and explicit:

1. Showrunner creates one 17-20 second scene with spoken text and cue markers.
2. Showrunner pushes that segment through `/producer/push_segment`.
3. Only after HeyGen accepts the text, showrunner arms `WordTracker` with the active segment.
4. `WordTracker` listens to `/producer/words`.
5. Browser wrapper posts `video.currentTime` anchors through `/control/video_started`; M1 republishes them via `/producer/session_clock`.
6. For each cue marker, `WordTracker` fires when the latest player clock reaches the matching word timestamp plus `lead_ms`.
7. `BrowserPipeline` receives the cue and asks `BrowserExecutor` to navigate, scroll, highlight, type, or click.

This is the right model. Do not replace it with wall-clock sleeps.

Browser scene boundary rule: a click on a visible link-like element (`navigate` affordance or `href`) is a page-changing handoff. It must be the final cue in the segment so the next planner call observes the new page before the avatar narrates it.

Real-run fallback rule: if Claude fails in a live run, do not use the demo-surface fake scene. Use the generic safe fallback that waits/scrolls the current page, then let the next planner turn recover.

Developer proof command:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
.venv/bin/python3 -m tools.probe_sync_and_runway
```

Expected result: `ok: true`, with no push above `30.0s`, one push at `30.0s`, no push without a session, and no browser cue fire until the player clock reaches the target word timestamp.

Voice-control tags are allowed only as a small delivery layer. `spoken_text` may include tags such as `[sighs]` or `[curious]`; `word_tracking_text` strips those tags before cue offsets are computed. The word tracker also ignores provider-emitted bracket/SSML control tokens so tags do not stall the prefix gate or move marker offsets.

## Current Runtime Constants

Showrunner autonomous loop defaults:

- Scene target in prompt: 17-20s speech, planner target 42-49 words for LLM-authored scenes.
- Segment duration validation: planner rejects scenes below `17.0s`; compiler hard-rejects scenes above `20.0s`.
- Authored-scene soft validation: planner rejects over `49` spoken words and asks for repaired JSON before anything is pushed.
- Speech estimate: `2.5 words/sec`.
- Push gate: `--heygen-push-below-sec 30`.
- First responsiveness test should keep `HEYGEN_PUSH_BELOW_SEC=30` and only change in-flight scenes to `2`. If continuity improves without feeling stale, then test `HEYGEN_PUSH_BELOW_SEC=25`.
- Push poll: `--push-poll-interval-sec 0.5`.
- In-flight scenes: `--max-in-flight-scenes 2` by default for continuity. Use `MAX_IN_FLIGHT_SCENES=1` for conservative stale-buffer tests.
- Handoff guard: unresolved page-changing cues block additional pushes even when the in-flight cap is `2`, so preflight/planned critique cannot speak before the visible browser actually navigates.
- Browser-action wait timeout: `120s`.
- Main loop tick: `0.25s`.
- Planner failure alarm: 3 consecutive failures.
- Browser failure alarm: 3 consecutive failures.
- Memory compaction: every 3 completed scenes by default; CLI currently passes `--compact-every 2`.
- Default live browser layout: fixed `obs-1080p` page viewport for headed live tools; use `--native-viewport` only when intentionally probing the real native Chrome viewport.
- Default browser channel: Google Chrome for headed/fullscreen, bundled Chromium for headless tests.

Browser executor defaults:

- Navigation timeout: `0ms` Playwright timeout, meaning no client-side timeout.
- Action timeout: `0ms` Playwright timeout, meaning no client-side timeout.
- Cursor speed scale: `1.0`.
- Scroll step: executor/lab default `95px`.
- Scroll step delay: executor/lab default `18ms`.
- Scroll settle: executor/lab default `160ms`.
- Scroll amount: `small_down/small_up` is about `28%` viewport; `down/up` is about `72%` viewport with overlap; `far_down/far_up` is about `145%` viewport.
- Scroll motion: cursor moves to the central content area, then wheel deltas follow an eased acceleration/deceleration curve.
- Scroll cursor: stays as the normal arrow. The cursor moves centrally for viewer comfort only.
- Cursor movement: 14-32 Bezier/eased steps with jitter plus configurable idle wander (`10px`, `3` steps by default). Explicit `wander` does larger reading/browsing drift.
- Scroll posture: if the cursor is already inside the central reading rectangle, scroll does not move it first.
- Target metadata: viewport elements now include deduped visible text, index, selector, region, geometry, and affordances (`type`, `click`, `navigate`, `read`) so the LLM can tell what it can type into, click, navigate through, or merely read/highlight.
- Search cue: `google_search` opens a Google tab, types the query where possible, and lands on results. It is a page-changing handoff; the next planner turn must observe the result page before narrating it.
- Browser-chrome limitation: Playwright controls the page viewport, not Chrome toolbar UI. Address-bar/back-button mouse animation needs an optional OS-level accessibility driver later; current `navigate_address_bar` attempts keyboard focus and falls back to `page.goto`.
- Persistent login option: set `SHOWRUNNER_BROWSER_USER_DATA_DIR` or pass `--browser-user-data-dir` to use a dedicated Chrome profile for Google sign-in/cookies. Do not point this at the operator's main Chrome profile.

Action-contract direction from Browser Use/OxyMouse review:

- Use Browser Use's good idea: LLM sees indexed elements, tabs, screenshot, selectors, affordances, and scroll state; LLM emits compact typed actions.
- Do not use Browser Use as the live runtime yet: its agent loop optimizes task success, not media-clock-synchronized show cues.
- Use OxyMouse's good idea: movement should have acceleration, deceleration, corrective phases, and tremor. `showrunner.movement_model` is the local lightweight implementation.
- Durable downloaded references live outside the repo at `/Users/ularkimsanov/Desktop/browser-agent-references/`.
- Cloud browser strategy: Bright Data and Browser Use Cloud are candidates for a remote CDP scout/unblocker or future `RemoteBrowserExecutor`, not the default OBS-visible v1 runtime. See `research/CLOUD_BROWSER_STRATEGY.md`.

Convenience run scripts:

- `scripts/01-login-browser-profile.sh` opens the browser lab with the persistent profile for manual Google login.
- `scripts/02-start-avatar.sh` starts M1 in external producer mode.
- `scripts/03-run-autonomous-show.sh` starts the real headed autonomous loop with the same browser profile and current pacing defaults.
- `scripts/04-open-local-views.sh` opens the local avatar/captions/debug/lab URLs.
- `scripts/00-stop-local-processes.sh` terminates stuck local lab/showrunner/M1 processes.

HeyGen/M1 pacing and lifecycle:

- API base: `https://api-canary.heygen.com`.
- Dedicated queue: enabled for this space.
- No-audio kill: dev-confirmed `30 minutes`.
- One host: every restart must release current stream with `final=true`, then `/cancel` if still streaming after grace.
- Seed text: about `45s` in `stream_orchestrator/config.toml` at 2.5 words/sec.
- Bootstrap continuation: disabled (`bootstrap_continuation_text=""`, threshold `0`).
- M1 placeholder feeder target low/high: `30s` / `55s`.
- M1 warmup cap: `60s`.
- M1 legacy max-silent floor: disabled/no-op (`0s` in config).
- Bootstrap timeout: `180s`.
- Steady status poll: `5s`.
- Teardown final grace: `5s`, poll every `0.5s`, cancel timeout `5s`.

Word tracker and media sync:

- Wrapper anchor resample: every `250ms`.
- SessionClock primary-player stale threshold: `2000ms`.
- Session-clock SSE poll: `250ms`.
- Words proxy reconnect/backoff poll: `1s`.
- Path B fixed wall-clock fallback: disabled.
- Player-clock poll: `50ms`.
- Player-clock stalled behavior: wait; do not fire cue until the media clock reaches the target word time.
- Absolute player-clock fallback: disabled.
- Prefix confirm tokens: first 3 word tokens.
- Prefix confirm timeout: `45s`.
- Tail marker timeout firing: disabled.
- Marker fire lateness warning/alarm: `100ms` / `1000ms`. This is telemetry only: after an `A-player` cue fires, log how far the actual fire time was from the latest player-clock schedule. It does not change cue timing.

LLM client defaults:

- Model env: `SHOWRUNNER_LLM_MODEL`, default `claude-sonnet-4-6`.
- Max tokens: `900`.
- Timeout: `30s`.
- Max retries: `2`.
- Temperature: `0.5`.
- System prompt uses Anthropic `cache_control: {"type":"ephemeral"}`.
- The API client is stateless per request; `LLMScenePlanner` maintains the multi-turn history client-side and resends history each call.

## LLM Session And Memory Direction

Current code does not create a fresh conversation every scene. `LLMScenePlanner` keeps a bounded client-side multi-turn history and sends only the latest raw turns on each scene call. It also sends the stable system prompt every call, but marks it with Anthropic prompt caching. That means the text is still in the request shape, but cache reads should reduce cost/latency when the prefix remains identical within the cache lifetime.

Do not move the hot path to Claude Code yet. The live stream hot path needs bounded latency, strict JSON, and deterministic browser cue timing. Claude Code / Agent SDK are better candidates for background work: daily memory consolidation, prompt/tone critique, source scouting, and transcript review. If we need hosted persistence later, Managed Agents memory stores and Dreams are a better conceptual fit than trying to make Claude Code be the live timing loop.

Recommended next LLM simplification:

- Replace "return JSON, then parse/repair" with Anthropic structured outputs (`output_config.format`) when the installed SDK/model supports it.
- Keep the planner split into two calls: scout page, then author from observed page.
- Keep local SQLite event log as source of truth for stream memory; add an out-of-band "dreaming" job later that reads transcripts/event logs and writes concise memory files.
- Keep memory files small and focused: show rules, recurring bits that worked, failure patterns, banned stale sources, and per-site learnings.
- Use `showrunner/tools/eval_llm_scene_planner.py` for prompt/personality changes before touching HeyGen. It stores sanitized request traces, raw responses, screenshots, latency, parsed scenes, and cue execution results.
- Current memory decision: send stable prompt + current page state + viewport screenshot + compact `PromptMemory` + latest bounded raw turns. Do not send the full show transcript forever.

Official docs checked:

- Anthropic prompt caching: https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching
- Claude API structured outputs: https://platform.claude.com/docs/en/build-with-claude/structured-outputs
- Claude Code memory: https://docs.anthropic.com/en/docs/claude-code/memory
- Claude API context windows: https://platform.claude.com/docs/en/build-with-claude/context-windows
- Managed Agents memory stores: https://platform.claude.com/docs/en/managed-agents/memory
- Managed Agents Dreams: https://platform.claude.com/docs/en/managed-agents/dreams

## Responsive Pacing Ladder

Current target is not "push as much as possible." It is "keep the avatar never-empty while leaving the smallest possible committed voice backlog for new events." Anything already pushed to HeyGen is effectively non-interruptible.

Current confident combo:

- Startup seed: ~45s first text on session create.
- Scene length: 17-20s target.
- Push gate: `--heygen-push-below-sec 30`.
- Polling: `--push-poll-interval-sec 0.5`.
- In-flight cap: `--max-in-flight-scenes 2`, with unresolved page-changing handoffs blocking the next push.
- Dedicated queue mode: no active producer-silence force-push path.
- Planner behavior: pre-plan one scene while current speech drains; repair one too-short or overlong Claude scene instead of failing the loop.

Tuning ladder:

Paused until HLS continuity is fixed. Do not tune the push gate lower while the player clock is resetting.

1. First regain media continuity at 30s: no currentTime backward jumps, no long stalls, no unmapped player-clock cues.
2. Then run at 30s until there are no audible gaps and media telemetry is clean.
3. Only then test 18s and 16s. Keep the lower value only if planner/browser median stays below the runway margin and HLS playback has no long stalls.

Historical dedicated-queue E2E sample on 2026-05-23 was not clean enough to tune lower:

- First dedicated request warmup: `43.16s`.
- First content push happened after runway had already reached `-1.09s`; push raised it to `14.37s`.
- Media sample: median clock lag `5.38s`, mean `7.30s`, mode bucket `2.1s`.
- Playback was not continuous: one HLS currentTime reset and five stall episodes, max stall `11.65s`, total stall `18.74s` over about 60.5s.
- Marker drift itself was good for fired markers: mean `8.78ms`, max `17.57ms`.
- Main software failures in that run: the old 16s cap rejected several Claude scenes, and multiple avatar player tabs could post competing clock anchors. The current cap is 20s.

Second dedicated-queue validation on 2026-05-23 was worse and confirms the issue is not just the runway threshold:

- Warmup: `9.91s`.
- First content push: runway `-7.85 -> 7.56s`; better than the previous negative `-29.98s`, but still already late.
- Media summary over the aborted validation: `continuous=false`, mean lag `42.04s`, median lag `41.68s`, max lag `76.34s`.
- HLS discontinuities: 4 backward jumps to `0`.
- Stalls: 13 episodes, total `79.61s`, max `12.92s`, median `4.05s`.
- Observed playback rate: `0.452x`.
- Marker fire paths in that historical run: 1 normal `A-player`, 1 old `A-player-fallback`, 1 old `tail-timeout`. Those fallback paths are now disabled, so the same situation should surface as waiting/unmapped sync failure instead of fake cue success.
- Conclusion: the media clock is not currently trustworthy enough for "perfect sync." Ask HeyGen whether `video.currentTime` is expected to be monotonic per realtime session and how `/words` timestamps map across HLS discontinuities.

Patch direction from that sample:

- Done: overlong Claude scene gets one explicit JSON-shortening repair call.
- Done: wrapper clock anchors carry a browser `client_id`; SessionClock ignores side-player anchors while the primary player is fresh.
- Done: media monitor can be opened with `clock=off` by default so diagnostic players do not affect marker timing.
- Done: debug UI now receives showrunner debug events with sanitized Claude requests, raw Claude responses, and browser executor outcomes.
- Next real run should use the new ~45s seed / 30s push gate baseline. First test media continuity with watchdog off/on and ask HeyGen for the intended HLS timeline contract.

## P0 Fix: Dedicated Queue, Cleanup, And Runway

Observed in real logs on 2026-05-22:

- `22:10:44Z` push accepted, runway `13.16 -> 41.55`
- `22:11:07Z` push accepted, runway `19.2 -> 55.47`
- `22:11:44Z` push accepted, runway `19.0 -> 54.4`
- `22:12:05Z` HeyGen completed with `idle_timeout`
- Supervisor logged `supervisor.external_producer_idle_timeout_exit`

Historical root cause in old 30s-idle runs:

- The loop had two competing concepts: runway gate and producer-silence force-push.
- M1 then exits on external-producer idle timeout instead of rotating or recovering.

Observed again in the real headed autonomous run on 2026-05-23:

- Command used then: `tools.run_autonomous_loop --real-llm --headed --layout-preset obs-1080p --autonomy-mode curious --max-scenes 3 --timeout-sec 480 --producer-silence-force-push-sec 20`
- Result: `ok=false`, `stop_reason=browser_failure_alarm`, `scenes_pushed=3`, `scenes_completed=0`, `marker_events_total=0`, `browser_actions_total=0`.
- Browser was live and navigated correctly, including a headed Chrome screenshot at `/tmp/showrunner_e2e_final.png`.
- The failure was the speech timeline: M1 still rotated from `idle_timeout`, and `WordTracker` abandoned active plus pending segments on swap before markers fired.
- Conclusion: with the old canary idle behavior, this is not a tuning problem. The long-running demo needs the dev-provided queue/idle runtime config. The explicit cleanup path now exists: clean `final=true` first, then hard `/cancel` if the session does not become terminal quickly.

Current fix state:

1. Done: remove the active showrunner producer-silence force-push path.
2. Done: set `max_silent_sec=0` and make it a no-op in M1 pacing.
3. Done: disable bootstrap continuation text.
4. Done: use one ~45s seed on session create, then runway-only showrunner pushes.
5. Keep `supervisor.py` recovery on external-producer `idle_timeout` as lifecycle recovery. It can still log loudly, but it should not end the stream process.
6. Done: fail in-flight scenes immediately when word tracking is abandoned by a session swap.

Acceptance:

- 30 minute fake run paced by runway only.
- 30 minute real run with no premature `idle_timeout`; if the stream is stopped or restarted, the previous session must show terminal status or be canceled first.
- If HeyGen still ends a session, M1 rotates and the OBS wrapper gets a new stream without manual restart.

## Browser Control Plan

Use local Playwright as the v1 executor, launching headed Google Chrome for production runs. It is deterministic, visible to OBS, and already passes local smokes.

Do not make browser-use, Browserbase, BrowserMCP, or Agent Browser the core runtime yet. They are useful research/scouting tools, but they do not solve speech/video synchronization and they can hide or abstract away exactly the browser state OBS needs to show.

Production operator command should use a real headed browser, for example:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
.venv/bin/python -m tools.run_autonomous_loop --fullscreen --real-llm --max-scenes 0 --timeout-sec 0
```

`--fullscreen` implies headed mode and `--browser-channel auto`, which resolves to Google Chrome. Headless/bundled Chromium remains for tests only. Headed Chrome now uses the native visible browser viewport by default, because an emulated `1920x1080` viewport can render inside a smaller macOS window and make screenshots disagree with what the operator/OBS sees. The layout preset is treated as the requested Chrome window size in headed mode and as the exact viewport in headless mode. Use `--emulated-viewport` only when you explicitly want fixed Playwright screenshot geometry instead of the real visible window.

On the current Mac display, the patched headed Chrome geometry measured:

- Real Chrome window: `outerWidth=1496`, `outerHeight=863`, `devicePixelRatio=2`
- Visible page viewport: `innerWidth=1496`, `innerHeight=776`
- `BrowserExecutor.viewport_size()`: `1496x776`

That is the geometry the planner, cursor math, screenshots, and OBS-visible page should now share.

Autonomy modes:

- `--autonomy-mode focused`: stay close to the stated show goal.
- `--autonomy-mode curious`: default; follow useful safe tangents when they improve the show.
- `--autonomy-mode free`: let the avatar pick any safe public read-only page, still grounded in visible page state.

Recommended production start:

```bash
.venv/bin/python -m tools.run_autonomous_loop \
  --fullscreen \
  --real-llm \
  --layout-preset obs-1080p \
  --autonomy-mode curious \
  --max-scenes 0 \
  --timeout-sec 0
```

### Browser polish requirements

- Cursor motion must be visible, curved, and configurable.
- Hover cursor should match the target: pointer for links/buttons, text cursor for selectable text/inputs.
- Clicks need a visible pulse or equivalent viewer-readable signal.
- Highlights should use native browser text selection when possible, not just a fake rectangle.
- Scrolls should be smooth, slow enough for viewers to read, and configurable.
- Planner cues must be viewport-aware: if viewers cannot see the referenced content, the browser must scroll first.
- The activity screen is the website/page itself, not a status dashboard.

### Two-phase browsing

The default autonomous loop now uses this two-phase shape:

1. Scout step:
   - Given show goal, memory, chat links, and current page, decide the next URL or local browser action.
   - Default `scout_navigation_mode=shadow_preflight`: do not move OBS-visible Chrome yet. Load/screenshot the scout URL in a hidden browser, store that observed page for Claude, and build a short spoken handoff scene with a real timed `navigate` cue so the visible page change is counted like every other browser cue.
   - Fallback `scout_navigation_mode=timed_handoff`: same visible timing behavior, but without hidden preflight analysis.
   - Escape hatch `scout_navigation_mode=immediate_observe`: navigate before narration so Claude can author from the destination page immediately. This is useful for evals, but less honest on stream because the page moves before a spoken cue.
2. Observe step:
   - Capture title, URL, visible text, buttons/links, screenshot, and blocker state from the actual page.
   - After a timed handoff, skip scouting once so the next planner turn critiques the page that just opened instead of immediately jumping away again.
3. Author step:
   - Generate 17-20 seconds of narration and 2-4 cues that refer only to visible or verified elements.
4. Validate step:
   - Reject cues with impossible selectors, offscreen highlights, blocked domains, or unsupported operations.
5. Commit step:
   - Push when the avatar runway is near-ready. Do not use producer-silence deadlines in the dedicated-queue hot path.

This keeps the LLM autonomous without letting it invent what will be on a page.

### Browser action rules

- Prefer `navigate`, `scroll`, `highlight`, and `point`.
- Use `click` only on green-tier public pages and only when the target is visible.
- Treat page-changing cues as handoffs. If a scene clicks or navigates to a new page, the next scene should observe that page before narrating specific details from it.
- Explicit page-changing authored cues (`navigate`, `new_tab`, `back`, `forward`, `switch_tab`, `close_tab`) are enforced as final-shot handoffs by the director.
- Pipelined preplanning is disabled while an unresolved page-changing cue is in flight. Once the timed browser action fires and logs, the planner can observe the new page while the avatar finishes the handoff narration.
- Use `type` only in local/demo-controlled inputs or explicitly safe public search boxes.
- Avoid login, signup, purchase, posting, private data, CAPTCHA, and bot-wall flows.
- If a site blocks or obscures the page, narrate the block briefly and move on.

### Cue cleanup

- Merge `showrunner/showrunner/cues.py` and `script_producer/script_producer/cues.py` into one shared schema.
- Remove positive `lead_ms` waiting from `BrowserPipeline`; `WordTracker` already applies lead.
- Keep negative lead for highlight/scroll polish.

## LLM Orchestration

The LLM should not directly manage continuous pushing. It should create scenes. The runtime manages when those scenes become committed speech.

Recommended queues:

- Draft queue: disposable, can be regenerated. Target around 120 seconds.
- Committed queue: near-term, not yet sent to HeyGen. Target 30-60 seconds; hard cap 90 seconds.
- HeyGen runway: already sent to avatar. Target 15-45 seconds; avoid going above 60 seconds unless intentionally running a long scripted segment.

Event policy:

- If a chat/repo/news event can be spoken within 60 seconds, voice it soon.
- If ETA is 60-120 seconds, visually acknowledge or schedule a short recap.
- If ETA is above 120 seconds, discard or summarize later. Do not create a stale pile.

Generation cadence:

- Generate the next scene while the current scene is speaking.
- Commit enough scenes to avoid gaps.
- Push to HeyGen only when runway is low in dedicated-queue mode.
- No bridge or force-push in the dedicated-queue hot path. If a bridge is ever reintroduced, it must be an explicit mode, not hidden idle logic.

## Avatar Personality

Canonical character spec: `HOST_CHARACTER.md`.

Working direction: a sharp live software critic, not a chatbot. Think late-night desk energy, senior engineer taste, source-aware skepticism, and quick specific jokes. The host can be mean to artifacts and decisions, but the joke needs receipts and the critique should usually end with one useful repair note.

From the local Poke files and provided links, useful principles are:

- Concise and human.
- Warm, but not sycophantic.
- Witty when the situation earns it.
- Never explain internal tool plumbing to the audience.
- Preserve the illusion of one coherent host even if multiple modules are working behind the scenes.
- Roast claims, websites, and product choices, not random people.
- Admit uncertainty quickly and move on.

Default show modes:

- Repo Roast Court: inspect a public GitHub repo, README promise, install path, examples, activity, docs link, and demo-to-substance ratio.
- Landing Page Smell Test: inspect the hero claim, product proof, screenshots, pricing, docs, and trust markers.
- Docs Interrogation: inspect quickstart clarity, copy-paste path, examples, error handling, and API reference shape.
- Demo Theater Watch: separate what looks impressive from what is actually demonstrated.
- Repair Minute: after a hard joke, give one concrete fix.

Suggested voice:

- "I am going to open this repo and see if the README is doing confidence or just wearing a blazer."
- "The README is wearing a blazer, but the install section came in sweatpants."
- "Good news: there is a quickstart. Bad news: it starts after the philosophy essay."
- "That screenshot is doing more brand strategy than product evidence."
- "Grandma With Claude Code Could Ship This" is a rare strongest verdict for visibly boilerplate or empty artifacts, not a default punchline.

Voice tags:

- ElevenLabs v3 prompting docs say square-bracket audio tags can guide delivery, including examples such as `[laughs]`, `[whispers]`, `[sighs]`, `[sarcastic]`, `[curious]`, and `[excited]`. Effectiveness is voice/model dependent, so treat them as seasoning, not structure. Source: https://elevenlabs.io/docs/best-practices/prompting
- Current rule: max one short tag per scene, never inside a cue anchor, and avoid the first three spoken words.
- Captions and word tracking strip/ignore these tags; the audio should carry the effect.

Avoid:

- Long monologues.
- Generic "as an AI" phrasing.
- Random internet insult comedy.
- Copying Poke's private/system prompt language.

Current transcript note:

- Current hard band is 17-20 seconds per segment. LLM-authored target is 42-49 words at 2.5 words/sec.
- The next transcript pass should keep the 42-49 word target while improving continuity between scenes.

## Demo Concepts

### Recommended v1: Live Critic Desk

The avatar explores public web pages, GitHub repos, docs, Wikipedia, arXiv, and selected news pages. It narrates what is on screen, syncs highlights/scrolls to key phrases, and gives evidence-based comedic verdicts.

Why this is best:

- Universal enough for launch traffic.
- Shows the streaming API clearly.
- Uses deterministic browser actions.
- Easy fallback path when a page blocks.

### v1.5: Repo Roast Court

Chat submits a GitHub URL. The avatar opens it, reads README/package metadata, highlights claims, and gives a funny but useful review.

Guardrails:

- Public GitHub only.
- No dependency install or code execution in the browser loop.
- Keep roasts about artifacts and decisions, not authors.

### v2: Paper To Whiteboard

The avatar opens an arXiv abstract, explains it, and draws a quick Excalidraw-style diagram. Good wow factor, but needs a more reliable activity-screen drawing layer.

### v2: Tool Trial

The avatar tries developer tools, docs, MCP demos, or browser automation examples in a controlled sandbox page.

### Later: Games

Only use turn-based games or games with a clean API. Real-time browser games are a poor fit for the current speech latency and no-interruption constraints.

## Research Notes

Primary-source research checked on 2026-05-22:

- Browser Use: https://github.com/browser-use/browser-use
  - Strong browser-agent framework. Better as a scout/reference than as the OBS-visible execution runtime.
- Browserbase: https://docs.browserbase.com/welcome/introduction
  - Cloud browser infrastructure. Useful for hosted browsing and replay, but local OBS capture still favors local Playwright.
- Agent Browser: https://github.com/vercel-labs/agent-browser
  - Useful experimental browser-agent direction. Not a replacement for the synced cue executor.
- BrowserMCP: https://docs.browsermcp.io
  - Exposes a browser to AI tools through MCP. Useful for manual/assistant workflows, less ideal for a deterministic 24/7 show runtime.
- Playwright input docs: https://playwright.dev/python/docs/input
  - Best fit for deterministic local browser actions.
- Selenium Actions API: https://www.selenium.dev/documentation/webdriver/actions_api/
  - Valid lower-level interaction model, but current code already has Playwright.
- OxyMouse: https://github.com/oxylabs/OxyMouse
  - Human-like mouse movement package. Useful for visual cursor polish, not as a stealth/bot-bypass strategy.
- HumanCursor: https://github.com/riflosnake/HumanCursor
  - Similar cursor-humanization idea. Use only for aesthetics.
- DeepMind AI Pointer: https://deepmind.google/blog/ai-pointer/
  - Supports the broader idea that pointer/cursor context helps agent control. It does not remove the need for deterministic browser execution.
- VedalAI Neuro SDK: https://github.com/VedalAI/neuro-sdk
  - Good for game integrations with explicit actions. Not a browser sync solution.
- Excalidraw MCP: https://github.com/excalidraw/excalidraw-mcp
  - Good candidate for a future diagram activity screen.

## Testing Baseline

Verified through 2026-05-23:

- `stream_orchestrator`: `124 passed`
- `showrunner`: `178 passed`
- `script_producer`: `38 passed`
- `tools.smoke_full_loop_fake`: passed with 3 browser actions and 3 marker events.
- `tools.smoke_autonomous_loop_fake`: passed with 3 browser actions and 3 marker events.
- `tools.smoke_browser_executor`: passed navigate, highlight, point, type, click, scroll, highlight.
- `tools.smoke_browser_scene_matrix --real-llm --headed`: passed across:
  - `github_trending`: navigate -> scroll -> highlight
  - `github_repo`: scroll -> highlight
  - `github_click_file`: scroll -> visible click on `CLAUDE.md`
  - `docs_quickstart`: scroll -> highlight command
  - `wikipedia`: scroll -> highlight
  - `arxiv`: highlight -> scroll -> highlight
  - Cursor overlay was visible in every recorded action.
  - Viewport screenshots saved under `/tmp/showrunner_scene_matrix`.
- `tools.smoke_llm_scene_planner --real --scout-first --browser-observe --headed`: passed after the personality pass:
  - scouted `https://github.com/microsoft/playwright`,
  - authored valid scroll/highlight cues from observed repo state,
  - produced a specific evidence-first transcript,
  - estimated speech length: 18.97 seconds / 50 words.
- `tools.run_autonomous_loop --real-llm --headed` against live HeyGen canary failed before the dedicated-queue flip because session swaps abandoned speech tracking before markers fired. This is now a P0 rerun against the dedicated queue, with explicit cancel-before-restart discipline.

Test gap:

- Real headed Chrome scout -> observe -> author smoke passed after the two-phase planner change.
- Short real HeyGen direct-push smoke passed; longer dedicated-queue soak has not been run yet.
- No test currently enforces one shared cue schema between showrunner and word tracker.
- Matrix screenshots are manually inspected today; they should become image assertions for cursor/selection/click visibility.

## Immediate Next Patch

1. Run one bounded real HeyGen E2E on the dedicated queue with the new ~45s seed / 30s runway gate, then verify cleanup reaches terminal status or `/cancel`.
2. Add startup preplanning before session create if the ~45s seed still leaves the first real content late.
3. Unify cue schemas or move cue parsing into a shared package.
4. Add browser visual QA assertions against the headed Chrome screenshot output, not just "smoke returned ok".
5. Tighten transcript length toward 35-42 words while preserving evidence-first humor.

## Roadmap

### Phase 0: Stabilize The Stream

Goal: the avatar keeps speaking for at least 30 minutes without manual rescue.

Tasks:

- Pace pushes only by runway in dedicated-queue mode.
- Keep old idle-limited behavior archived/documented, not active in the hot path.
- Recover M1 sessions on external-producer idle timeout.
- Add bridge speech for cases where no committed segment is ready.
- Add soak metrics: max no-audio gap, session swaps, cue drift, browser action success rate.
- Run fake soak first, then real canary soak.

Depends on:

- HeyGen `/text` accepting short bridge segments reliably.
- The wrapper continuing to post video clock anchors after session swaps.

### Phase 1: Make Browser Scenes Boringly Reliable

Goal: every spoken cue has a visible browser action, and failed pages degrade gracefully.

Tasks:

- Convert the one-shot scene planner into scout -> observe -> author -> validate.
- Keep the default two-phase scout -> observe -> author flow on.
- Validate selectors/visible text before committing speech.
- Keep the first allowlist small: GitHub, docs pages, Wikipedia, arXiv, selected news pages.
- Improve blocker handling for cookie banners, login walls, bot walls, paywalls, and ad overlays.
- Keep Playwright as the OBS-visible executor.

Depends on:

- Phase 0 stability.
- A reliable page snapshot format with visible links, buttons, headings, and screenshot.

### Phase 2: Personality And Show Format

Goal: the avatar sounds like a live host with taste, not a generic explainer.

Tasks:

- Create a compact host persona prompt.
- Create segment styles: open, inspect, roast, compare, recap, bridge, chat-response.
- Add "roast but useful" rules for GitHub repos and public pages.
- Add a line editor/pass that removes bland filler before speech is committed.
- Keep segments short enough that the show can react to new inputs.

Depends on:

- Browser scenes staying accurate. Personality should never compensate for fake or wrong page observations.

### Phase 3: Chat And External Inputs

Goal: chat can steer the show without creating stale speech backlog.

Tasks:

- Add chat/link intake queue.
- Classify events into voice-now, visual-only, recap-later, or discard.
- Surface ETA in logs/debug UI so we know when a chat item will be spoken.
- Start with GitHub repo URLs as the first supported chat-driven input.

Depends on:

- Pacing policy that caps committed and HeyGen runway.
- Repo/page safety validation.

### Phase 4: Higher-Wow Activity Screens

Goal: add demos beyond browsing without destabilizing v1.

Candidates:

- Repo Roast Court: inspect public GitHub repos and give useful comedic critique.
- Paper To Whiteboard: arXiv page plus Excalidraw-style diagram.
- Tool Trial: compare docs/tools in tabs and narrate the differences.
- Turn-based games: only if the game has a clean browser/API action surface.

Depends on:

- Stable stream and cue sync.
- Dedicated activity modules with their own smoke tests.

### Phase 5: 24/7 Operations

Goal: leave the stream on for days.

Tasks:

- Add process supervisor scripts.
- Add health dashboard for stream status, HLS age, word SSE age, cue drift, browser failures, and LLM failures.
- Add automatic fallback mode if LLM/browser fails.
- Add daily log rotation and artifact cleanup.
- Add a "safe idle show" loop that does not need live web browsing.

Depends on:

- Real soak tests.
- Clear cost/concurrency limits from HeyGen and LLM providers.
