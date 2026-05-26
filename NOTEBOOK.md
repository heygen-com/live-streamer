# Live Streamer Notebook

Working notes for Codex / Claude Code handoff. This is intentionally informal:
observations, hypotheses, decisions, eval ideas, and traps to avoid.

Last updated: 2026-05-25

## Sync Truth

- The HLS/player clock is the only acceptable truth for browser cue timing.
- Normal stalls are okay: if `video.currentTime` stops because HLS playback stalls, cues should wait.
- Backward resets are not okay: if `video.currentTime` jumps from a later time back to `0`, then `/words` timestamps may no longer share the same monotonic timeline as the player. That is why sync becomes fundamentally unreliable unless HeyGen provides a monotonic media anchor or confirms how timestamps map across discontinuities.
- Fixed wall-clock fallback is disabled. No Path B.
- Tail marker timeout firing is disabled. If a cue cannot be mapped to the player clock, it should not fake success.
- Direct showrunner runway must also use player-clock truth. When `player_clock_ready=true`, M1 reports runway as `cumulative_speech_seconds - sample_video_current_time_sec`. If HLS stalls and `video.currentTime` freezes, the reported runway freezes too.
- `player_clock_ready=false` is a hard showrunner push hold. Do not send cue-bearing scenes while the wrapper/player anchor is missing, stale, or session-mismatched; the headed browser would have no reliable timing source.
- `word_tracker` uses `sample_video_current_time_sec` directly when the anchor includes it, and rejects anchors older than `2s`. Old wall-clock extrapolation is only a compatibility fallback for old-shaped anchors.
- "Drift warn/alarm" means marker-fire lateness telemetry, not a pacing rule: after an `A-player` cue fires, compare actual fire time to the latest player-clock schedule. `100ms` warns about scheduler/anchor jitter; `1000ms` is alarm-grade and likely means the clock mapping went wrong.
- If a word timestamp exists before a player anchor arrives, keep the cue pending until the matching player clock appears and reaches that timestamp. If the word timestamp itself is missing, the cue is unmappable.

## Current Runtime Baseline

- Startup seed: about 45s at 2.5 words/sec.
- Scene target: 17-20s. LLM-authored planner target is now 42-49 words; fallback/template narration may still pad up to the broader 43-50 hard band.
- Push gate: runway <= 30s.
- Max in-flight scenes: 2 by default. Use `MAX_IN_FLIGHT_SCENES=1` only for conservative stale-buffer tests.
- Planner behavior: may prepare the next scene while one scene is already pushed/in flight; the pusher still waits for in-flight count before sending it to HeyGen.
- Scout navigation mode: default `shadow_preflight`. Scout-selected pages are opened/screenshot in a hidden browser for Claude, while OBS-visible page changes remain spoken `navigate` cues. `timed_handoff` is the no-preflight fallback; `immediate_observe` remains an explicit eval/dev mode.
- Page-changing cues block the next push until the cue resolves, so the avatar does not critique a page before the visible browser moves. Non-scout page-changing scenes also block preplanning; scout handoffs may still preflight in shadow but cannot push a follow-up before the visible handoff cue fires.
- Claude temperature: 0.5.
- Browser nav/action Playwright timeouts: 0, meaning no client-side timeout.
- Bootstrap continuation: disabled.
- Producer-silence force-push: removed from active showrunner path.
- Persistent Google login flow: run `scripts/01-login-browser-profile.sh`, sign into the dedicated account in the headed Chrome window, stop that lab with Ctrl-C, then run `scripts/03-run-autonomous-show.sh`. Both use `.browser-profile` unless `SHOWRUNNER_BROWSER_USER_DATA_DIR` is set. Do not run both against the same profile at once.
- Cloud browser conclusion: copy their CDP/profile/proxy/live-preview strategy later, but keep local headed Chrome for v1 until remote CDP passes our media-clock cue and OBS-capture tests.

## Target Validation Notes

- `element:N` remains the preferred LLM cue target because it is tied to the current viewport snapshot and resolves before execution.
- Plain `text=...` targets are now validated against the current viewport snapshot when snapshot elements exist. This blocks offscreen DOM matches such as the real `text=clangd-lsp` failure before the scene is pushed.
- Text validation allows visible substrings. Example: `text=Browser automation` is valid if the viewport element text is `Browser automation headline`.
- CSS/role selectors are still allowed because the snapshot is a compact affordance map, not a full DOM mirror. Do not pretend this proves the selector is visible; E2E still has to test execution.
- Planner repair now covers `too wordy` authored scenes. A 49-word scene is acceptable because it is about 19.6s at 2.5 wps; 50+ words still repair before push. A 42-word scene is accepted as a near-minimum estimate rather than failing at 16.8s.

## 2026-05-25 Bounded Run Notes

User run:

```bash
scripts/03-run-autonomous-show.sh
```

This stopped normally, not by crash:

- Script default `SHOWRUNNER_MAX_SCENES` is `3`.
- Stop reason was `max_scenes_reached`.
- Browser layout was correct: actual viewport and screenshot were both `1920x1080`.
- Push gate was `30s`, but pushes 2 and 3 happened at runway about `21s` and `20s` because `max_in_flight_scenes=1` waited for the previous scene to complete before sending the next segment.

Transcript:

1. Opened `https://github.com/Lum1104/Understand-Anything` with the scout handoff line.
2. Primary planner failed and safe fallback spoke a diagnostic line: "The planner tripped..."
3. The same safe fallback repeated.

Fix applied after this run:

- Safe fallback no longer speaks internal diagnostics such as "planner tripped" or "fallback mode".
- It now says a natural host line about slowing down, keeping the camera honest, and scrolling for visible evidence.
- Future segment completion events include `fallback_reason` so we can diagnose primary planner failure without putting it in the avatar's mouth.
- Live autonomous defaults now use `max_in_flight_scenes=2` so the next prepared non-page-changing scene can be pushed before the previous browser cues fully resolve. This is the continuity setting; set `MAX_IN_FLIGHT_SCENES=1` for conservative stale-buffer tests.
- Safety guard: unresolved page-changing handoffs still block the next push. The next scene may be preplanned from shadow preflight, but it should not be sent to HeyGen until the visible browser navigate/click/back/new-tab cue has fired.

Pacing implication:

- Lowering `HEYGEN_PUSH_BELOW_SEC` below `30` mostly affects the first push or already-ready scenes. In this run, steady pushes were blocked by the one-in-flight cap, not by the `30s` runway gate.
- With `max_in_flight_scenes=2`, keep `HEYGEN_PUSH_BELOW_SEC=30` for the first comparison run. Only test `25` after verifying the extra in-flight scene removes the audible gap without feeling stale.

## 2026-05-25 Repo Critic Correction

User-observed problem:

- The host spent too much time on GitHub metadata and file-tree trivia.
- Visible destinations were sometimes opened via direct `navigate` instead of clicking the link already on screen.
- The voice still sounded like a generic tour guide, not a sharp recurring streamer character.
- A persistent Chrome profile may carry page zoom and make the OBS browser look shifted/cropped even when the Playwright viewport is correct.

Fix applied:

- Planner prompt now says GitHub repo reviews must answer product substance first: what it does, how to run it, where the demo/examples/docs are, and what concrete repair note follows.
- Stars, branches, tags, commits, sponsor buttons, nav tabs, global chrome, and file-tree trivia are explicitly demoted unless they prove a maintenance point.
- Browser scout scoring now boosts README/docs/about/homepage/example/install/demo targets and penalizes repo chrome/metadata.
- Director rejects direct `navigate`/address-bar navigation when the exact URL is already visible as a viewport element; the planner must click the visible element instead.
- Browser executor sends Chrome zoom reset (`Meta+0` on macOS) on startup and page changes.
- Planner repair can now run two repair passes. This is needed because real Claude failures chained: first repair fixed length but still mentioned repo metadata, or fixed visibility but stayed too long.
- Segment budget is now `42-49` planner words. The prior `43-48` band was too brittle in real eval: 42 words is 16.8s by estimate and acceptable near the 17s lower bound, while 49 words is still only 19.6s.

Real eval after fixes:

```bash
cd showrunner
uv run python -m tools.eval_llm_scene_planner --real-llm --scenario github_repo --turns 2 --no-scout --execute-cues --viewport-width 1920 --viewport-height 1080 --temperature 0.5 --out-dir /tmp/showrunner_llm_eval_repo_critique_20260525_g
```

Result:

- `ok_turns=2`, `failed_turns=0`.
- Author latency mean `8.36s`; LLM call latency mean `5.57s`.
- Scene estimates: `18.0s`, `19.2s`.
- Final successful behavior: scroll to README quickstart, highlight install command, then inspect workflow table and highlight Claude/AI-agent rows.

Full five-scenario prompt eval after the broader planner/director prompt pass:

```bash
cd showrunner
uv run python -m tools.eval_llm_scene_planner --real-llm --scenario github_repo --scenario playwright_docs --scenario wikipedia --scenario arxiv --scenario github_trending --turns 2 --no-scout --execute-cues --viewport-width 1920 --viewport-height 1080 --temperature 0.5 --out-dir /tmp/showrunner_prompt_iter4_20260525
```

Result directory: `/tmp/showrunner_prompt_iter4_20260525/20260525T215729Z`.

- `10/10` turns valid across GitHub repo, Playwright docs, Wikipedia, arXiv, and GitHub Trending.
- `20/20` browser cues executed successfully. Eval now fails the turn if cue execution fails.
- Authoring latency mean `11.02s`; LLM call mean `4.79s`; author-call mode bucket `9s`.
- Speech estimate mean `18.4s`, min `16.8s`, max `19.6s`.
- Cue mix: `highlight=9`, `scroll=5`, `point=3`, `navigate=2`, `click=1`.
- Host voice heuristic pass rate `0.6`. Qualitatively: much better than the old generic tour guide, but still not the final Jon-Stewart/Poke-level character.

Rejected experiment:

- Added a soft prompt line requiring a small human reaction beat and discouraging two static highlights on one viewport.
- Rerun `/tmp/showrunner_prompt_iter5_20260525/20260525T220226Z` fell to `8/10` turns valid.
- Failure modes: one too-short repair and one invalid click/navigate ordering.
- Decision: reverted the experiment. Do not hard-gate or over-prompt "human-ness" until the eval can prove it helps.

Current honest assessment:

- The planner now produces stream-safe, cue-executable, mostly evidence-first scenes from real page data.
- It is not yet as alive as the desired character. The next quality jump should come from a better scored few-shot library / transcript pass, not from another broad instruction sentence.
- Browser movement variety is okay but not enough. The prompt prefers two-shot scenes for latency and pacing; more wandering needs either 3-shot storyboards with stricter timing or executor-side idle micro-wander while Claude is not changing pages.

LLM context reality:

- The API is stateless; the showrunner keeps continuity client-side.
- Every planner call sends the stable system prompt, but the Anthropic client marks it for ephemeral prompt caching.
- Each call also sends bounded recent history (`max_history_messages=8`), current page text, current viewport elements/geometry/affordances, scroll state, recently visited URLs, compact prompt memory, and an optional screenshot.
- It does not send an unlimited whole-show transcript.

## LLM Quality Problem

The hard problem is not JSON validity; it is making the planner behave like a believable live host:

- Sounds like one coherent person with opinions and memory.
- Writes natural spoken narration, not checklist narration.
- Uses visible evidence before roasting.
- Connects one scene to the next.
- Treats browser actions as performance beats.
- Chooses when to dwell on a page vs click/navigate.
- Avoids hallucinating content from pages not yet observed.

## LLM Eval Harness Direction

Run prompt/model/page-state experiments as controlled evals:

- Keep page, screenshot, model, temperature, schema, and history fixed.
- Change exactly one variable: prompt wording, memory shape, page payload shape, screenshot inclusion, visible-elements detail, or output schema.
- Capture latency from request start to final text.
- Store raw request, raw response, parsed scene, validation errors, word count, estimated seconds, cue count, cue types, and evaluator scores.
- Use both code-grade and LLM-grade checks.

Implemented harness:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
.venv/bin/python3 -m tools.eval_llm_scene_planner --real-llm --scenario github_repo --turns 1 --execute-cues --out-dir /tmp/showrunner_llm_evals_real
```

Useful variants:

- Add `--no-scout` to compare one-call authoring against scout -> observe -> author.
- Add `--no-screenshot` to test how much the viewport image helps.
- Add `--headed` when the operator wants to watch the controlled Chrome window.
- Add `--include-image-base64` only when exact request payloads are needed; otherwise request traces store image hash/size and screenshot file path.

Latest real observations:

- Scout path run `/tmp/showrunner_llm_evals_real/20260524T021015Z`: valid `19.2s` / `48` words. Scroll and highlight both executed. Script has a concrete repair note. Authoring path was `10008.48ms`.
- No-scout path run `/tmp/showrunner_llm_evals_real/20260524T015809Z`: valid `20.0s` / `52` tracking words. Scroll and highlight both executed. Authoring path was `10351.4ms`.
- Scout is not free: it adds a separate LLM call, but it can choose a better page before authoring. For a known starting URL, no-scout can be faster and more direct.
- The planner needed explicit per-shot word ceilings. "43-50 words total" was not enough; when repair-note pressure increased, Claude overshot hard.
- Four-scenario batch `/tmp/showrunner_llm_evals_real_batch/20260524T032348Z`: `3/4` valid before the handoff/repair fixes. All Claude call mean `4315.96ms`, 1s-bucketed mode `2000ms`. Vision author call mean `5618.01ms`, mode `4000ms`.
- Post-fix Wikipedia rerun `/tmp/showrunner_llm_evals_real_batch/20260524T033002Z`: valid `18.8s`. All Claude call mean `4267.17ms`, mode `2000ms`. Vision author call mean `5188.6ms`, mode `4000ms`.
- Handoff bug fixed: authored-scene page-change detection now starts from observed `snapshot.url`, not the model's top-level `url`.
- One-shot repair now covers page-changing handoff errors and malformed/targetless authored cues.
- Browser Use-style contract eval `/tmp/showrunner_llm_evals_index_contract/20260524T054613Z`: `3/3` valid across GitHub repo, GitHub trending, and Playwright docs. Author turn latency mean `9425.99ms`, mode `10000ms`; all Claude call mean `4020.57ms`, mode `3000ms`; vision author call mean `4711.61ms`, mode `3000ms`.
- Important finding: GitHub Trending initially allowed a click on a visible link-like file target followed by a scroll/verdict in the same segment. That is wrong because the clicked page was not observed yet.
- Implemented fix: clicks on viewport elements with `navigate` affordance or `href` are now page-changing handoffs. If such a click is not the final authored shot, the scene is rejected/repaired.
- Handoff-fix rerun `/tmp/showrunner_llm_evals_handoff_fix/20260524T055240Z`: valid `17.6s`; final cue is the `CLAUDE.md` click, with no post-click scroll or narration about the new file.
- Real HeyGen one-scene run `autonomous-loop-1779602353545`: sync path worked, but planner fell back to the old deterministic demo scene after primary overlong/repair failure. It pushed `Realtime Path` / `css=#topic-box` onto GitHub Trending, so only the navigate action succeeded. Marker drift was good: `45.8ms`, `42.3ms`, `39.6ms`, all `A-player`.
- Fix from that run: real-LLM fallback now uses `ViewportSafeFallbackSceneClient`, a generic safe fallback that only waits and scrolls the current page. It no longer emits demo-specific targets.
- HeyGen cleanup from that run succeeded: orchestrator sent `final=true`; terminal status did not arrive within 5s; `/cancel` returned `cancelled=true`.

Proposed score dimensions:

- `valid_schema`: JSON/schema parses.
- `duration_ok`: 17-20s.
- `cue_anchor_ok`: every cue anchor appears in narration.
- `cue_target_ok`: every target is present in viewport elements or safe selector.
- `page_grounded`: claims are visible or explicitly marked as speculation.
- `scene_continuity`: connects to prior scene without repeating.
- `host_voice`: sharp, funny, evidence-first, not generic.
- `performance_feel`: actions feel timed to speech beats.
- `handoff_ok`: page-changing action is final factual beat.
- `latency_ms`: measured wall time.

## Initial Research Notes

- Anthropic eval guidance says define specific, measurable success criteria, build task-specific evals, automate where possible, and use LLM graders only with detailed rubrics. Source: https://platform.claude.com/docs/en/test-and-evaluate/develop-tests
- Anthropic structured outputs now support `output_config.format` JSON schema and can reduce parsing/schema failures. They also have grammar compilation/caching behavior, so schema stability matters. Source: https://platform.claude.com/docs/en/build-with-claude/structured-outputs
- Anthropic prompt caching is useful for stable system prompts and long multi-turn prefixes; cache lifetime defaults to 5 minutes. Source: https://platform.claude.com/docs/en/build-with-claude/prompt-caching
- Google ADK separates session, state, memory service, eval sets, and trace debugging. Useful pattern: current session is not long-term memory; memory is ingested and retrieved separately. Sources: https://adk.dev/evaluate/ and https://google.github.io/adk-docs/sessions/memory/
- OpenAI eval guidance emphasizes reproducible agent evals, traces, datasets, and prompt optimization. Useful pattern: build a dataset of page states and grade each run. Source: https://platform.openai.com/docs/guides/agent-evals
- OpenAI Agents memory distinguishes session history from distilled memory files. Useful pattern: progressive disclosure memory summary first, detailed memories only when relevant. Source: https://openai.github.io/openai-agents-python/sandbox/memory/

## Memory Architecture Hypothesis

Do not send all history forever.

Implemented baseline: `LLMScenePlanner` now caps raw history to the latest 8 messages by default. This is short-term continuity only. Long-term continuity must come from compact memory summaries and future retrieval/dreaming files.

Hot path per LLM request should include:

- Stable system prompt, prompt-cached.
- Current page state and screenshot.
- Last 2-4 scene summaries, not full JSON forever.
- Current show goal/personality summary.
- Small retrieved memory snippets relevant to the page/source/mode.
- Maybe the immediately previous raw scene JSON if continuity needs it.

Fallback policy:

- Do not use demo-surface fake cues in real runs.
- If primary Claude fails, fallback should buy time with current-page wait/scroll only.
- It should say fallback mode plainly enough for operators to diagnose, but not sound like a crash report on stream.

Off-path memory should ingest:

- Scene JSON.
- Transcript.
- Browser action outcomes.
- LLM validation failures.
- User/operator feedback.
- Good bits that should recur.
- Bad sources/sites/pages.

Nightly or manual "dreaming" job should produce:

- `HOST_CHARACTER.md` patches or suggestions.
- Source blacklist/whitelist notes.
- Per-site tactics.
- Prompt failure patterns.
- Few-shot examples that scored highly.

## Browser Command Lab Direction

Build an operator UI that controls a real headed Chrome instance and exposes every browser action:

- Navigate.
- Scroll variants and speed knobs.
- Cursor movement speed/curve knobs.
- Point.
- Highlight native text selection and overlay fallback.
- Click with visible pulse.
- Type.
- Back/forward/new tab/switch tab.
- Wait.
- Screenshot current viewport.

The UI should be separate from the stream output. It is for visual QA: user clicks buttons/settings and watches the real headed Chrome react.

Implemented:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
.venv/bin/python3 -m tools.browser_command_lab --port 8788 --initial-url about:blank
```

Current running lab URL in this Codex session: `http://127.0.0.1:8788/`.

The lab has:

- Built-in fixture page at `/fixture`.
- Buttons to relaunch the controlled headed Chrome instance and bring Google Chrome to the front. Chrome is still launched automatically when the lab process starts; the buttons are for operator clarity/recovery.
- Buttons for navigate, point, highlight, click, type, wait, wander, Google search, keyboard Enter/Backspace/Delete/hotkey, scroll variants, back, forward, new tab, switch tab, close tab, screenshot.
- Motion controls for cursor speed scale, scroll step px, scroll step delay, scroll settle, cursor wander px, and cursor wander steps. The UI no longer overwrites these fields while they are focused.
- Visible target suggestions from the current viewport snapshot. Suggestions are deduped by text and now show indexes plus affordances: `type`, `click`, `navigate`, `read`.
- Suggestions now set targets as `element:N`. The director and executor resolve those indexes back to the current viewport selector/text before action execution. This mirrors Browser Use's "known indexed elements" contract and avoids asking the LLM to invent selectors.
- Snapshot state now includes `scroll_state`: `pages_above`, `pages_below`, `vertical_percent`, `can_scroll_up`, and `can_scroll_down`. This is sent to Claude and shown in the command lab summary.
- Tab pills are rendered from current tabs. Click a pill or type an index in Value, then use Switch Tab.
- Action log with success/error, duration, URL, cursor, and screenshot paths.

Post-QA browser behavior:

- Scroll uses actual native Chrome viewport height, moves the cursor into the central content area, then uses eased wheel deltas instead of constant-speed chunks.
- Scroll now skips the pre-scroll center move if the cursor is already inside the central reading rectangle. In the lab smoke, cursor stayed at `515,212` before and after `small_down`.
- Scroll keeps the cursor icon as the default arrow. The central move is only a visual reading posture, not a grab operation.
- `small_up/small_down` are available for small contextual nudges; `down/up` are page-ish moves with overlap; `far_down/far_up` are for getting through hero/header density.
- Highlight does a visible drag-style text selection before the native/DOM selection is applied.
- Type moves to the field, clicks it, then types with per-character delay.
- Cursor wander/micro-motion is configurable and used around point/click/scroll/wait. The explicit `wander` action now does larger browsing/reading drift, not just tiny tremor.
- The overlay is re-injected before actions so normal page loads do not break cursor/scroll/highlight.
- `google_search` opens Google in a new tab, types the query into the search box if possible, and lands on the results page. It is a good final handoff when the host mentions a niche concept, library, paper, acronym, or visual term that viewers may not know.
- After `google_search`, the cursor moves to a natural viewing posture on the results page instead of parking bottom-left. Latest lab smoke landed around `516,212`.
- Use a dedicated persistent Chrome profile for Google login, not the operator's normal Chrome profile:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
SHOWRUNNER_BROWSER_USER_DATA_DIR=/Users/ularkimsanov/Desktop/live-streamer/.browser-profile \
  .venv/bin/python3 -m tools.browser_command_lab --port 8788 --initial-url https://google.com
```

Then sign into the dedicated Google account manually once in the headed Chrome window. The same profile can be reused by autonomous runs with `--browser-user-data-dir /Users/ularkimsanov/Desktop/live-streamer/.browser-profile`.

Fixture smoke passed for config edit, small smooth scroll with default cursor, invalid URL rejection, new tab, switch tab, drag-style highlight, click-before-type, larger wander, and Google search.

Latest index/scroll smoke:

- `point element:4` resolved to the fixture button and moved the visible cursor there.
- `type element:1` resolved to the fixture input and typed into it.
- `scroll down` moved the cursor to a central reading posture, kept the default cursor icon, and updated scroll telemetry from top-of-page to about `62.2%` depth.

Important limitation:

- Playwright controls the web page viewport, not Chrome's own toolbar/back/address UI. True cursor-to-address-bar/back-button animation is not reliable through Playwright. The `navigate_address_bar` cue tries the browser keyboard shortcut and falls back to `page.goto`; detail `keyboard_unconfirmed_goto` means the fallback was used. For real toolbar mouse animation, we would need a separate OS-level accessibility driver, and that is much more fragile.

## Browser-Use / OxyMouse Review Notes

Browser Use patterns worth copying:

- It presents browser state to the LLM as structured state with tabs, URL, title, screenshot, DOM state, and an indexed selector map.
- Its tools use explicit actions such as navigate, click by index, input text by index, switch/close tab by tab id, scroll by pages, and send keys.
- It detects scrollable elements and exposes scroll information such as pages above/below and scroll percentage.
- Decision: copy the state/action-contract ideas, not the runtime. Browser Use is optimized for task completion; our runtime is optimized for OBS-visible deterministic actions scheduled by avatar word timestamps.
- Durable local clone: `/Users/ularkimsanov/Desktop/browser-agent-references/browser-use`.
- Link-click handoff rule: any visible element with `navigate` or `href` is treated as a new-observation boundary. Use it as the final beat in a segment.

OxyMouse patterns worth copying:

- It is a movement generator designed to work with Playwright/Selenium-style libraries.
- It offers Bezier, Gaussian, Perlin, and Oxy algorithms.
- The Oxy algorithm explicitly models acceleration, precise movement, deceleration, corrective movement, and tremor.
- Decision: keep our internal lightweight path generator for now, but add Oxy-like phases over time. Pulling the package into the hot path is not necessary yet.
- Durable local clone: `/Users/ularkimsanov/Desktop/browser-agent-references/OxyMouse`.

Implemented from this review:

- `showrunner.movement_model.cursor_path()` now owns phased cursor paths.
- `showrunner.movement_model.wheel_deltas()` now owns eased scroll deltas.
- `showrunner.movement_model.wander_targets()` now owns reading/browsing drift.
- `research/BROWSER_AGENT_PATTERNS.md` records the longer review.

One browser quirk: Playwright returns `response=None` for same-page hash back/forward, so the detail says `no_history` even when the URL hash changes. It is harmless for the visible action.

## Runway And Sync Probe

Implemented:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
.venv/bin/python3 -m tools.probe_sync_and_runway
```

Latest result: `ok: true`.

It proves:

- Runway `30.01s` does not append text.
- Runway `30.0s` does append text.
- Missing session id does not append, even if runway is negative.
- A navigation cue marker does not fire with no player anchor.
- It still does not fire when player clock is below the target timestamp.
- It fires once via `A-player` when player clock reaches the word timestamp.
- Missing word timestamp creates no scheduled marker task.

## Real E2E Trace Notes — 2026-05-24

Trace artifact:

```bash
/tmp/showrunner_e2e_trace_20260524T103858Z
```

Files:

- `timeline.jsonl`
- `summary.json`
- `markers.jsonl`
- `showrunner.sqlite`
- `final_browser.png`

Key facts:

- Showrunner pushed and completed 5 real scenes.
- M1 accepted 5 text pushes with runway source `player_clock`.
- 8 cues fired, all through `A-player`.
- Browser executed 7 actions; 1 action failed because the target had no visible box: `text=clangd-lsp`.
- One planner call failed repair because the segment was `20.80s`, above the `20s` hard cap.
- Claude latency from the trace: scout mean `2.96s`; scene mean `4.84s`; max scene call `8.55s`.
- Marker alignment drift from `markers.jsonl`: mean `274ms`, max `478ms`.
- The important runway proof: old producer-estimated runway went deeply negative while player-clock runway stayed meaningful. At the final push, player-clock runway was `21.73s` while the old estimator was around `-53s`.
- While the HLS player was stale, player-clock runway stayed flat instead of continuing to drain. That fixes the specific "runway keeps decreasing while video is stale" bug.
- The player later reset from `123.791s` to `4.134s` after the showrunner had already stopped. This exposed a needed guard: accept the player clock only if it is fresh and not jumping backward.

Code changes from this trace:

- `SessionClock` now rejects large backward jumps from the same primary player.
- Per-anchor timing logs are now DEBUG, not INFO.
- `trace_live_e2e.py` now reports player-clock flat runs/backward resets, LLM latency by phase, compact error summaries, and exits after sustained M1 unreachable time.

Hardening completed after this trace:

- Layout pass: headed live tools now default to fixed OBS viewport and the probe confirms `1920x1080` screenshots.
- Target validation pass: LLM-authored `text=` targets are rejected when the current viewport snapshot has elements and the target text is not visible.
- Planner budget pass: LLM-authored scenes now target `42-49` words and repair 50+ word scenes before push.

Next validation from this trace:

- Run one new real E2E trace to confirm the offline target/budget hardening removes the `text=clangd-lsp` and `20.80s` classes in live operation.

## Browser Layout Notes — 2026-05-24

The live browser should not use native macOS fullscreen dimensions. Native viewport is physically real, but it breaks the stream contract:

- Native fullscreen probe reported CSS viewport `1496x776`.
- The screenshot was `2992x1552` because of Retina device pixels.
- That means the LLM screenshot, Playwright viewport geometry, OBS composition, and the user's visual expectation can all disagree.

Live/default rule now:

- Use fixed viewport by default for headed live tools.
- `obs-1080p` means page viewport and screenshots are exactly `1920x1080`.
- `--native-viewport` exists only for manual debugging.

Probe command:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
uv run python -m tools.probe_browser_layout --headed --layout-preset obs-1080p --screenshot /tmp/showrunner_layout_headed_fixed.png
```

Expected:

- `configured_viewport`: `1920x1080`
- `executor_viewport`: `1920x1080`
- `screenshot_size`: `1920x1080`

## Open Questions

- Does HeyGen guarantee `/words` timestamps are relative to a monotonic session timeline even if HLS playlist/media timeline resets?
- Can HeyGen expose `EXT-X-PROGRAM-DATE-TIME`, media sequence anchors, or another monotonic playback timestamp?
- Should LLM output storyboard actions as `authored_shots`, or should we split into `narration_beats` and let deterministic code compile cues?
- How much page state is enough: full visible text + selected elements + screenshot, or more DOM/ARIA geometry?
- Should memory retrieval happen before scout, before authoring, or both?
