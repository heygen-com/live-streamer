# Project Status

> **TL;DR 2026-05-28:** Episode v2 (Plans 1–7), §7+§8 transitions + autonomous trending discovery, Plan 8 cross-session anti-repeat, CostCap, Notifier, VerdictStore + leaderboard overlay, voice-tags v2 — all SHIPPED. Chat ingester (Module 4) is built and waits on env vars to engage. Test suites: showrunner 896, stream_orchestrator 167, chat_ingester 87, script_producer 47 (1,197 total). See [CHANGELOG.md § 2026-05-28](CHANGELOG.md) for the full list; see [docs/operations/mac-mini-setup.md](docs/operations/mac-mini-setup.md) for unattended 24/7 ops. Plan 9 (chat-pulse + @-mentions) is the next major piece — spec only.
>
> **Operational gotcha to know:** chat consumption requires `SHOWRUNNER_EPISODE_MODE=true` AND `CHAT_QUEUE_DB=state/chat_queue.sqlite` in the showrunner's environment (see [.env.example](.env.example)). Without both, Module 4 happily writes rows that the avatar never reads.
>
> ⚠️ **Sections below this point describe the architectural state as of 2026-05-22.** They remain accurate about the legacy/showrunner pivot framing, but for current test counts and active work, trust [CHANGELOG.md](CHANGELOG.md) over the test-count tables further down.

---

# Project Status — 2026-05-22 (historical)

> Comprehensive snapshot of the AI Twitch streamer project. Picks up where [HANDOFF.md](HANDOFF.md) left off (which is now historical — from 2026-05-20). If you're a fresh session, read this first.

**HARD RULE that has not changed**: never read, grep, or reference anything under [ai-twitch-streamer/](ai-twitch-streamer/). The user explicitly excluded it as a prior abandoned attempt.

> ⚠️ **Major architectural pivot (2026-05-22)**: a fourth module exists at [showrunner/](showrunner/) that supersedes [script_producer/](script_producer/). Script-producer is now LEGACY per its own [LEGACY_REPO_REVIEW_PROTOTYPE.md](script_producer/LEGACY_REPO_REVIEW_PROTOTYPE.md) — new work goes into `showrunner/`. The streamer is moving from "generate scripts about GitHub repos" to "LLM plans browser scenes; Playwright performs them while avatar narrates in sync." See § Showrunner module (new architecture) below.

---

## TL;DR — what the system does today

A 24/7 Twitch stream of a HeyGen photo avatar narrating something. **Two parallel content stories** in the codebase right now:

1. **The legacy "M2 script_producer" story** (script_producer → M1 → OBS captures avatar): generates GitHub-review scripts via Claude, pushes them as text deltas. Avatar speaks; activity pane shows static repo screenshots. Working, stable.
2. **The new "showrunner" story** (showrunner → M1 → OBS captures Playwright browser as main + avatar as corner): LLM plans scenes (browser action + narration + cues, planned together); Playwright performs the scene in a visible browser window; HeyGen narrates in sync. **This is the target architecture going forward.**

Four processes total:

| Process | Path | Port | What it does | Status |
|---|---|---|---|---|
| **Module 1** (`stream_orchestrator`) | [stream_orchestrator/](stream_orchestrator/) | 8765 | Owns the HeyGen Avatar Realtime v3 session lifecycle, serves HTML browser sources (wrapper/captions/activity/debug), and is the integration surface between every other module. **Frozen except for bug fixes — except for [http_server.py](stream_orchestrator/stream_orchestrator/http_server.py) which is the explicit shared integration surface.** | Stable |
| **Module 2** (`script_producer`) | [script_producer/](script_producer/) | n/a | **LEGACY.** Pre-showrunner: fetches GitHub repo data, generates scripts via Claude (Sonnet 4.6), pushes them through M1's `/producer/append`. Still works; do not extend. See [LEGACY_REPO_REVIEW_PROTOTYPE.md](script_producer/LEGACY_REPO_REVIEW_PROTOTYPE.md). | Frozen, working |
| **Module 3** (`activity_screen`) | [activity_screen/](activity_screen/) | n/a | Playwright daemon that takes screenshots of GitHub repo pages when SEG_START markers fire (M2-era). Will likely be obsoleted by the showrunner's own browser_director once the new architecture replaces M2 end-to-end. | Stable, M2-era |
| **Showrunner** (`showrunner`) | [showrunner/](showrunner/) | n/a | **The new content brain.** LLM scene planner + browser_director + browser_executor (Playwright) + commit_queue + buffer_policy + memory. Plans scenes, performs them in a visible browser, drives HeyGen narration through M1's `/producer/push_segment` + CUE markers. See § Showrunner module below. | New, in development |

**Known test counts as of 2026-05-25**:

| Module | Suite | Result |
|---|---|---|
| M1 | `cd stream_orchestrator && uv run pytest -q` | **136 passed** |
| M2 (legacy timing library) | `cd script_producer && uv run pytest -q` | **46 passed** |
| M3 | `cd activity_screen && uv run pytest -q` | **8 passed** |
| Showrunner | `cd showrunner && uv run pytest -q` | **233 passed** |
| **Total** | | **423 passed** |

The legacy pipeline (M1 + M2 + M3) has been verified live end-to-end against `api-canary.heygen.com` multiple times. The showrunner pipeline (M1 + showrunner) has a documented demo path in [showrunner/DEMO_RUNBOOK.md](showrunner/DEMO_RUNBOOK.md) but isn't yet the steady-state architecture.

---

## What changed since [HANDOFF.md](HANDOFF.md) (2026-05-20)

A lot of pieces landed across two parallel work streams:

### Stream A — captions, debug UI, sync infrastructure (worked in this session)

- **Playback-clock fix shipped by Codex earlier in this window**: the wrapper page re-anchors on every `playing` event (HTMLMediaElement) and posts `{wall_time_at_session_t0_ms, sample_video_current_time_sec}` to `/control/video_started`. M1 stores in `SessionClock`, broadcasts via `/producer/session_clock` SSE. Module 2's `word_tracker` uses that anchor to schedule SEG_START / SEG_END / VIEW / HIGHLIGHT marker fires at the wall-clock moment the avatar speaks them. See [stream_orchestrator/stream_orchestrator/session_clock.py](stream_orchestrator/stream_orchestrator/session_clock.py).
- **Wrapper also re-anchors on `waiting`** so stall-induced anchor drift is caught at stall start, not just resume. See [wrapper.html:286-302](stream_orchestrator/stream_orchestrator/wrapper.html#L286-L302).
- **`ANCHOR_RESAMPLE_MS` reduced from 10s → 250ms** in the wrapper. This bounds the worst-case anchor staleness so captions/cues can't race through stalls.
- **Direct showrunner runway now uses player-clock truth when available**. `/producer/runway`, `/debug/state`, and `/producer/push_segment` prefer the wrapper's sampled `video.currentTime`; `player_clock_ready=false` holds showrunner pushes, and `word_tracker` rejects anchors older than `2s`.
- **`/captions` OBS source landed**. [stream_orchestrator/captions.html](stream_orchestrator/stream_orchestrator/captions.html). Editorial register (lowercase Montserrat 400, soft shadow, no thick stroke, no per-word highlight, ~5-7vh font), phrase-grouped (≤4 words per phrase, broken at punctuation / max-words / ≥0.4s pause), with lookahead-based pre-rendering — when a phrase's first word fires, we peek into `pendingQueue` to find every word that belongs to that phrase, render them all in the inactive slot with `visibility: hidden`, then `tickRender` flips them visible as each `start` crosses `playerT`. Layout is locked from the first frame, no leftward word-sliding, properly centered. Two slots crossfade between phrases. `CAPTION_OFFSET_MS = 0` is a manual calibration knob in the file if pipeline lag needs a constant adjustment.
- **`/debug` OBS source landed**. [stream_orchestrator/debug.html](stream_orchestrator/stream_orchestrator/debug.html). Side-by-side avatar video + counters: `video.currentTime` (media timeline) vs `wall_elapsed` (real-world) vs drift (cumulative stall time) + live `/producer/words` stream with per-word status (pending / active / spoken) + stall badge. Eye-check tool, not for OBS — open in a regular browser tab while M1 is running. Click-to-enable audio on first interaction.
- **Placeholder corpus collapsed** from 35 Stoic paragraphs to 10 in-persona dev-observation paragraphs (~40s loop). See [stream_orchestrator/placeholder_corpus.txt](stream_orchestrator/placeholder_corpus.txt). Corpus only fires when M2 is silent — once producer is feeding, it stops entirely.
- **Seed text** changed from `"Welcome back. Let's see what we've got."` to `"..."` (ellipsis renders as silence on ElevenLabs). API still requires `min_length=1` so we can't drop it entirely.
- **M2 over-buffering fixed**. `[script_producer/producer_config.toml]` `queue_target_minutes` dropped from 30 → 2. Total pipeline lookahead (M2 SQLite + M1 queue + canary buffer) now caps around 3-4 min instead of 30+ min. Also saves Claude credits.
- **Ctrl-C teardown fixed**. [supervisor.py:464-498](stream_orchestrator/stream_orchestrator/supervisor.py#L464-L498) now POSTs `final=true` to canary on `supervisor_exit` and `bootstrap_timeout`. No more 30s zombie sessions blocking restart.
- **M2 `KeyError('html_url')` defensive fix**. [script_producer/script_producer/github_client.py:124-145](script_producer/script_producer/github_client.py#L124-L145) — if GitHub returns 200 with missing `html_url`/`full_name`, raise a clean `GitHubError` so the tier_generator skips and rolls another tier instead of KeyError-crashing.

### Stream C — paused keepalive removed (2026-05-22)

Reviewing the feeder's safety-net behavior in light of measured canary pipeline latency and browser-cue desync:

- **Paused external-producer mode now appends no keepalive text at all.** M1 owns only `seed_text`; after that, showrunner owns every spoken token.
- **Reason**: keepalive speech can grow stale runway and interject unrelated filler, which is worse for browser-sync demos than letting a broken session idle out and recover.
- Removed keepalive config fields from [config.py](stream_orchestrator/stream_orchestrator/config.py) and [config.toml](stream_orchestrator/config.toml). Tests in [test_feeder.py](stream_orchestrator/tests/test_feeder.py) now pin that paused feeder never appends.

### Stream B — CUE markers + showrunner mode (Codex, in parallel)

A new architectural concept: **timed browser automation via CUE markers**. Codex added this while I was away.

- **New module `script_producer/script_producer/cues.py`** — defines `BrowserCue` dataclass with fields `op`, `target`, `value`, `lead_ms`. Allowed ops: `navigate`, `click`, `scroll`, `highlight`, `point`, `type`, `wait`. `lead_ms` is in range `[-5000, 5000]` — negative values let a cursor move *before* the spoken word, enabling pre-positioning. `parse_payload()` rejects non-JSON, unknown ops, non-integer or out-of-range `lead_ms`, etc. Raises `CuePayloadError` on invalid input.
- **`markers.py`** extended to parse `[CUE: {"op": "...", "target": "...", ...}]` markers alongside the existing `SEG_START`/`SEG_END`/`VIEW`/`HIGHLIGHT`.
- **`word_tracker.py`** fires CUE markers through `/producer/marker_fired` with `lead_ms` applied to the scheduled wall-clock fire time (`_marker_lead_ms()` helper).
- **`prompts/generation_system.txt`** now instructs Claude on CUE authoring (strict JSON, allowed ops, lead_ms semantics).
- **M1 `_MarkerFiredRequest`** accepts `marker_type=CUE` (regex `r"^(SEG_START|SEG_END|VIEW|HIGHLIGHT|CUE)$"`).
- **M1 `activity.html`** has the browser-side consumer: parses the CUE payload's `op` field and renders a focus rectangle / pointer cursor at the named target. Operations supported in the proof layer: `navigate`, `scroll`, `highlight`, `point` (see the `cue-focus` and `cue-cursor` styles + the `showCueAtTarget` handler in [activity.html](stream_orchestrator/stream_orchestrator/activity.html)).
- **`POST /producer/direct_mode`** + **`POST /producer/push_segment`** — new endpoints for an external "showrunner" producer that wants to bypass M1's placeholder feeder and push text directly into the active HeyGen session. `direct_mode` toggles `supervisor.external_producer_mode` (pauses/resumes the placeholder feeder). `push_segment` does a runway-gated direct push (rejects with 409 if runway > `max_runway_sec`). See [http_server.py:389-478](stream_orchestrator/stream_orchestrator/http_server.py#L389-L478).
- **`PlaceholderFeeder.pause()/resume()`** added. In paused mode the feeder appends no text; if showrunner goes silent, the session may idle out rather than speaking stale filler. Tested by [test_feeder.py](stream_orchestrator/tests/test_feeder.py).
- **`tools/demo_no_heygen.py`** — boots M1's HTTP surface with stubbed supervisor/ingestor. Producer endpoints return 503 (no session); activity endpoints work fully. Use this for offline M3 integration testing when HeyGen credit is exhausted.
- **New tests** pinning the above: [test_direct_producer.py](stream_orchestrator/tests/test_direct_producer.py), [test_feeder.py](stream_orchestrator/tests/test_feeder.py), [test_activity_page.py](stream_orchestrator/tests/test_activity_page.py), [test_debug_page.py](stream_orchestrator/tests/test_debug_page.py), and [script_producer/tests/test_cues.py](script_producer/tests/test_cues.py).

---

---

## Showrunner module (new architecture)

[showrunner/](showrunner/) — ~4000 LOC across 20 production files + 23 test files. The new content brain for the streamer.

### Why it exists

Per [LEGACY_REPO_REVIEW_PROTOTYPE.md](script_producer/LEGACY_REPO_REVIEW_PROTOTYPE.md), M2's design has structural limitations: anchored to GitHub repo review, treats scripts as the primary queue rather than disposable drafts, no durable multi-day memory, doesn't model browser actions as first-class. The showrunner addresses all four.

### Core architecture (three-tier buffer)

The buffer policy in [showrunner/showrunner/buffer_policy.py](showrunner/showrunner/buffer_policy.py) defines three stacked queues:

| Layer | Knob (default) | What lives here |
|---|---|---|
| Draft backlog | `draft_low_sec=120s` | Unauthored scene outlines the planner generates speculatively |
| Committed queue | `committed_target_sec=45s` / `committed_max_sec=90s` | LLM-approved scenes (browser plan + narration + cues), ordered and ready to push |
| HeyGen runway | `heygen_push_below_sec=30s` / `heygen_target_high_sec=42s` | Audio actually sent to canary |

The pipelined flow: planner runs ahead drafting scenes, commit step approves them into the committed queue, pusher waits for HeyGen runway to fall below the gate then pushes the next committed scene via `/producer/push_segment`. Decoupled, so the LLM call latency doesn't stall the audio path.

### Key modules

- **`autonomous_loop.py`** (595 lines) — the orchestrator. Pipelined planner + pusher. Waits for runway gate, retries benign runway races.
- **`llm_scene_planner.py`** (478 lines) — Claude plans scenes. A scene = browser action + narration text + timed cues, all planned together.
- **`browser_director.py`** + **`browser_executor.py`** + **`browser_pipeline.py`** + **`browser_scout.py`** — visible Playwright browser execution. Real navigate/click/scroll/highlight/type/wait ops fired at HeyGen word timestamps via the CUE marker channel.
- **`commit_queue.py`** — accepted-but-not-yet-pushed scenes, ordered.
- **`buffer_policy.py`** — decides DRAFT_MORE / COMMIT_FROM_DRAFT / PUSH_TO_HEYGEN / WAIT each tick.
- **`memory.py`** (198 lines) — durable multi-day memory store.
- **`event_log.py`** (164 lines) — SQLite-backed event audit.
- **`scripted_show.py`** + **`segment_plan.py`** — for the curated-demo path (vs autonomous_loop's open-ended planner).
- **`idle_wander.py`** — what the host does when there's nothing scheduled.
- **`cue_events.py`** + **`cues.py`** — same CUE schema as M2's [cues.py](script_producer/script_producer/cues.py).
- **`producer_client.py`** + **`sse_client.py`** — talks to M1.

### How the showrunner uses M1's contract

The showrunner is the consumer of the new `/producer/direct_mode` + `/producer/push_segment` endpoints. The flow:

1. Showrunner calls `POST /producer/direct_mode {enabled: true}` on startup → M1 pauses its placeholder feeder.
2. Showrunner's autonomous loop drafts scenes via Claude in the background. Each scene = `{browser_plan, narration_text, cues}`.
3. Pusher worker monitors `GET /producer/runway`. When `runway_sec <= heygen_push_below_sec` (default 30s), and `committed_queue_sec > 0`, it calls `POST /producer/push_segment` with the next committed scene's narration + markers.
4. M1 forwards the text to canary, returns `runway_after`.
5. word_tracker (in showrunner now) listens on `/producer/words` SSE for canary's word timestamps, schedules CUE marker fires at the correct wall-clock moment using the same anchor-based math we built earlier.
6. browser_executor receives marker_fired events and performs the planned ops in the Playwright browser at the right moment.

The showrunner's `heygen_push_below_sec=30s` is the active runway mechanism. Legacy producer-idle force-push logic is disabled for the dedicated-queue runtime; cleanup is handled by `final=true` plus `/cancel` when needed.

### How to run the demo

Per [showrunner/DEMO_RUNBOOK.md](showrunner/DEMO_RUNBOOK.md):

```bash
# Terminal 1
cd stream_orchestrator
uv run python -m stream_orchestrator

# Terminal 2 (after supervisor.session_ready logs)
cd showrunner
../activity_screen/.venv/bin/python -m tools.run_scripted_show --headed --segments 1
```

Note the unusual venv crossover: the showrunner reuses activity_screen's venv for Playwright. Use `--segments 3` for a multi-segment pass.

### OBS scene for the showrunner story

- **Main**: the headed Playwright browser window (captured via OBS Window Capture). The browser is what the audience watches.
- **Corner**: the avatar wrapper at `http://127.0.0.1:8765/` as a small Browser Source.
- **Captions overlay**: optional `http://127.0.0.1:8765/captions` strip.
- **Debug**: `http://127.0.0.1:8765/debug` for the human, not the scene.

---

## Current architecture — quick reference

### The integration surface

[stream_orchestrator/stream_orchestrator/http_server.py](stream_orchestrator/stream_orchestrator/http_server.py) is the **only** cross-module contract. Every endpoint here is part of either M1↔M2 or M1↔M3. Other M1 files (`supervisor`, `session`, `client`, `poller`, `pacing`, `producer_queue`) are "frozen except for bug fixes". `http_server.py` is the carve-out.

| Endpoint | Direction | Purpose |
|---|---|---|
| `GET /` | M1 → OBS | Avatar wrapper page (hls.js + anchor POST) |
| `GET /current_hls` | (deprecated) | Polling fallback for `/control/sessions` |
| `GET /control/sessions` | M1 → wrapper SSE | Pushes session_change events on rotation |
| `POST /control/video_started` | wrapper → M1 | Anchor POST: `{session_id, wall_time_at_session_t0_ms, sampled_at_wall_ms, sample_video_current_time_sec}` |
| `GET /producer/session_clock` | M1 → M2 + captions SSE | Broadcasts the latest anchor |
| `GET /producer/words` | M1 → captions + debug + M2 SSE | Proxies HeyGen `/words` word stream; survives session swap via `event: swap` |
| `POST /producer/append` | M2 → M1 | Enqueue script (sentences split + markers parsed) |
| `GET /producer/runway` | M2 polls | Returns current runway / queue depth / session_id |
| `POST /producer/direct_mode` | external producer → M1 | Pauses/resumes M1's placeholder feeder (showrunner mode) |
| `POST /producer/push_segment` | external producer → M1 | Direct push to active session with runway gate; 409 if runway > threshold |
| `POST /producer/marker_fired` | M2 word_tracker → M1 | Marker fired: `marker_type ∈ {SEG_START, SEG_END, VIEW, HIGHLIGHT, CUE}` + payload |
| `GET /activity` | M1 → OBS | Activity-screen browser source (also consumes CUE markers via SSE) |
| `GET /activity/segments` | M1 → activity.html + M3 SSE | Pushes marker events |
| `GET /activity/screenshot/{key}.png` | M3 wrote → M1 serves | Playwright PNG cache |
| `GET /captions` | M1 → OBS | Captions browser source |
| `GET /debug` | M1 → eye-check browser | Live timing-debug UI |
| `POST /debug/rotate_session` | manual | Forces session rotation for testing |

### Time model

The whole pipeline runs on three different clocks. The fixes from Stream A make sure they reconcile correctly:

| Clock | Where | Notes |
|---|---|---|
| **Media timeline** | `video.currentTime`, `word.start`/`word.end` | Server-defined; HeyGen's `LIVE_REPLAY` HLS playlist starts at t=0 (the first audio sample of the session) per [lib/streaming/client.py:50](lib/streaming/client.py#L50). Stops advancing during HLS stalls. |
| **Wall clock** | `Date.now()` | Real-world. Never stops. |
| **Anchor** | `wall_time_at_session_t0_ms = Date.now() - video.currentTime * 1000` | The bridge. Re-sampled every 1s + on every `playing`/`waiting` event. Broadcast via `/producer/session_clock` SSE so word_tracker + captions can schedule from it. |

`word.start` is in seconds on the media timeline. To get the wall-clock moment a word will play: `anchor.wall_time_at_session_t0_ms + word.start * 1000`. The captions page recomputes this every animation frame using the latest anchor — anchor updates take effect immediately, no in-flight stale timers.

---

## What's not yet wired (intentional gaps)

- **CUE consumers beyond `activity.html`**: word_tracker fires CUE markers and `/producer/marker_fired` accepts them, but only the activity page's proof layer (cue-focus rectangle + cue-cursor pointer) consumes them today. No external browser automation (e.g., real Chrome via Playwright) listens yet. The infrastructure is there; the next consumer needs to be built.
- **HyperFrames compositions as live OBS sources**: feasibility was proven during this session (the shimmer-sweep demo played correctly when loaded as a vanilla browser source — see [hyperframes-3/registry/components/](file:///Users/ularkimsanov/Desktop/hyperframes-3/registry/components)). PoC files were removed after confirmation. The architecture for layering this in cleanly: a controller HTML page subscribing to `/activity/segments` SSE, swapping iframe `src` to the right composition (URL-param templated) when SEG_START / VIEW / CUE fires. Out of scope until the MVP is solid.
- **Twitch chat input**: discussed as a future "priority queue" tier in M2's tier_router — currently only trending/backlog/patter tiers exist.

---

## Operational reference

### Run everything

Three terminals (or one with tmux). M1 first, then M2 and M3 in any order — both wait gracefully for M1.

```bash
# Terminal 1 — Module 1
cd /Users/ularkimsanov/Desktop/experiment-framework/stream_orchestrator
uv run python -m stream_orchestrator

# Terminal 2 — Module 2 (after M1's session.streaming.first_observed shows up)
cd /Users/ularkimsanov/Desktop/experiment-framework/script_producer
uv run python -m script_producer

# Terminal 3 — Module 3 (Playwright screenshot daemon)
cd /Users/ularkimsanov/Desktop/experiment-framework/activity_screen
uv run python -m activity_screen
```

If Playwright complains: `uv run playwright install chromium` once in the `activity_screen` dir.

### Stop cleanly

Ctrl-C in each terminal (preferred — M1's teardown fix now POSTs `final=true`). Fallback:

```bash
pkill -INT -f "python -m script_producer"; sleep 2; pkill -INT -f "python -m stream_orchestrator"; pkill -INT -f "python -m activity_screen"
```

### Offline demo (no HeyGen credit)

```bash
cd /Users/ularkimsanov/Desktop/experiment-framework/stream_orchestrator
uv run python -m tools.demo_no_heygen
# then in another terminal, simulate marker events:
curl -X POST http://127.0.0.1:8765/producer/marker_fired \
  -H 'content-type: application/json' \
  -d '{"marker_type":"SEG_START","payload":"astral-sh/ruff","repo_url":"https://github.com/astral-sh/ruff","segment_id":"demo-1"}'
```

### Reset M2's "covered repos" (unblock trending tier)

M2 has a 14-day cooldown on covered repos. If a fresh session keeps picking patter only, all candidate repos are in cooldown — wipe the table:

```bash
cd /Users/ularkimsanov/Desktop/experiment-framework/script_producer
sqlite3 producer_state.db "DELETE FROM covered_repos;"
```

### OBS browser-source dimensions

| Source | URL | Recommended W×H | Position |
|---|---|---|---|
| Avatar wrapper | `http://127.0.0.1:8765/` | 1920 × 1080 | Full canvas |
| Captions | `http://127.0.0.1:8765/captions` | 1920 × 220 (strip) or 1920 × 1080 (full) | Strip: drag to lower-third. Full: stays in place via CSS. |
| Activity screen | `http://127.0.0.1:8765/activity` | 1280 × 800 or scaled | Wherever fits the scene |
| Timing debug | `http://127.0.0.1:8765/debug` | (open in regular browser; not for OBS) | n/a |

Properties: uncheck "Shutdown source when not visible" + "Refresh browser when scene becomes active". When iterating on HTML, click "Refresh cache of current page" — all four routes serve fresh-from-disk so no daemon restart needed for HTML changes.

---

## Tuning knobs that matter

### Wrapper / captions tuning

| Knob | File | Default | Effect |
|---|---|---|---|
| `ANCHOR_RESAMPLE_MS` | [wrapper.html](stream_orchestrator/stream_orchestrator/wrapper.html) | **250** | How often the wrapper re-anchors. Was 1000ms (visible "race-then-catch-up"). Was 10000ms before that. |
| `player_clock_ready` | [http_server.py](stream_orchestrator/stream_orchestrator/http_server.py) | true only with fresh matching anchor | Direct showrunner push hold. If false, do not trust runway for browser-synced speech. |
| `CAPTION_OFFSET_MS` | [captions.html](stream_orchestrator/stream_orchestrator/captions.html) | 0 | Constant ms offset for captions. Positive = delay, negative = earlier |
| `MAX_WORDS_PER_PHRASE` | [captions.html](stream_orchestrator/stream_orchestrator/captions.html) | 4 | Phrase boundary cap |
| `PAUSE_THRESHOLD_SEC` | [captions.html](stream_orchestrator/stream_orchestrator/captions.html) | 0.4 | Inter-word pause that triggers a phrase break |
| `font-size: clamp(48px, 7vh, 96px)` | [captions.html](stream_orchestrator/stream_orchestrator/captions.html) | (clamp) | Caption size. Middle value tunes full-canvas; min tunes strip-mode |

### M1 session + pacing

| Knob | File | Default | Effect |
|---|---|---|---|
| `seed_text` | [config.toml](stream_orchestrator/config.toml) | ~30s warmup phrase | First text sent to HeyGen on session create (API requires min_length=1). Spoken on every session create + every hour-mark rotation. |
| `max_silent_sec` | [config.toml](stream_orchestrator/config.toml) | 15.0 | Feeder's silence safety floor. Below the 30s server-side idle timeout. |
| `target_low_sec` / `target_high_sec` | [config.toml](stream_orchestrator/config.toml) | 30 / 55 | M1's runway pacing band (M2/legacy path) |
| `warmup_cap_sec` | [config.toml](stream_orchestrator/config.toml) | 60 | Pre-streaming push cap |
| `max_session_time_sec` | [config.toml](stream_orchestrator/config.toml) | 3600 | Server enforces; sessions rotate hourly |
| `bootstrap_timeout_sec` | [config.toml](stream_orchestrator/config.toml) | 180 | Bootstrap wait. With `max_consecutive_bootstrap_failures=3`, M1 exits 1 after 3 timeouts in a row. Worth wrapping in systemd for 24/7. |

### Showrunner buffer policy

| Knob | File | Default | Effect |
|---|---|---|---|
| `draft_low_sec` | [buffer_policy.py](showrunner/showrunner/buffer_policy.py) | 120.0 | LLM-drafted scenes target. Below this, planner drafts more. |
| `committed_target_sec` | [buffer_policy.py](showrunner/showrunner/buffer_policy.py) | 45.0 | Committed (approved) scene queue target. |
| `committed_max_sec` | [buffer_policy.py](showrunner/showrunner/buffer_policy.py) | 90.0 | Hard cap on committed queue. |
| `heygen_push_below_sec` | [buffer_policy.py](showrunner/showrunner/buffer_policy.py) | 30.0 | Pusher fires `/producer/push_segment` when canary runway drops to this. |
| `heygen_target_high_sec` | [buffer_policy.py](showrunner/showrunner/buffer_policy.py) | 42.0 | Runway above this is considered over target/stale. |

### M2 (legacy)

| Knob | File | Default | Effect |
|---|---|---|---|
| `queue_target_minutes` | [script_producer/producer_config.toml](script_producer/producer_config.toml) | 2 | M2's local SQLite buffer (legacy) |
| `[backlog].cooldown_days` | [script_producer/producer_config.toml](script_producer/producer_config.toml) | 14 | Don't recover repos within this window |

---

## The user's working preferences

Carried forward from the original [HANDOFF.md](HANDOFF.md):

1. **Named abstractions in their own files**.
2. **Document escape hatches; do not pre-build them**.
3. **Discrete state machines for multi-step confirmations**.
4. **Alarm-grade signals with thresholds**, not INFO spam.
5. **Live verification is the done-criterion** — tests passing alone doesn't close a phase.

Plus learned this session:
- Match scope of action to scope of request — don't over-engineer.
- Modules can run in any order; lead with the simplest correct config change before reaching for abstractions.
- HyperFrames feasibility was proven and reverted on the same turn — keep the foundation clean until ready to layer.

---

## Key files at a glance

```
stream_orchestrator/
├── stream_orchestrator/
│   ├── http_server.py        # the integration surface — all cross-module endpoints
│   ├── supervisor.py         # session lifecycle, recovery, external-producer mode
│   ├── session.py            # per-session state + push methods
│   ├── feeder.py             # corpus fallback feeder + pause/resume
│   ├── client.py             # HeyGen Avatar Realtime v3 API client
│   ├── poller.py             # status poller (bootstrap + steady-state)
│   ├── pacing.py             # runway estimator + batch builder
│   ├── persistence.py        # SQLite session/audit log
│   ├── producer_queue.py     # SentenceSource + ScriptIngestor
│   ├── activity_state.py     # ActivityState for /activity/segments SSE
│   ├── session_clock.py      # ClockAnchor / SessionClock (anchor broadcast)
│   ├── corpus.py             # placeholder corpus loader
│   ├── wrapper.html          # avatar HLS player (hls.js + anchor)
│   ├── activity.html         # activity-screen OBS source (incl. CUE consumer)
│   ├── captions.html         # captions OBS source (editorial, phrase-grouped)
│   └── debug.html            # eye-check timing debug UI
├── tools/
│   └── demo_no_heygen.py     # offline demo for M3 integration
├── tests/                    # 107 tests
├── config.toml
└── placeholder_corpus.txt

script_producer/
├── script_producer/
│   ├── pipeline.py           # main loop (tier_generator + feeder + word_tracker)
│   ├── tier_generator.py     # generates scripts up to queue_target_minutes
│   ├── selectors.py          # tier router (trending / backlog / patter)
│   ├── trending.py           # GitHub trending scraper
│   ├── backlog.py            # SQLite-backed curated repo list
│   ├── patter.py             # standalone monologue tier
│   ├── generator.py          # Claude API caller (script generation)
│   ├── refine.py             # Claude API caller (refine + validate retries)
│   ├── validator.py          # script content checks
│   ├── markers.py            # parses [SEG_START: ...] / [VIEW: ...] / [CUE: {...}] etc.
│   ├── cues.py               # CUE payload schema + BrowserCue dataclass
│   ├── word_tracker.py       # consumes /producer/words, fires marker_fired
│   ├── queue_feeder.py       # polls /producer/runway, pushes to /producer/append
│   ├── persistence.py        # SQLite (covered_repos, queued scripts, etc.)
│   ├── github_client.py      # GitHub REST client with retry/rate-limit
│   ├── claude_client.py      # Anthropic SDK wrapper
│   ├── iterate.py            # tools/iterate.py — refine-loop dev harness
│   ├── draft_backlog.py      # batch-author the seed backlog from a seed list
│   ├── last_resort.py        # final-fallback content if all tiers fail
│   └── logging_setup.py
├── prompts/
│   ├── generation_system.txt # main Claude prompt (incl. CUE authoring instructions)
│   ├── patter_system.txt
│   └── backlog_drafter_system.txt
├── seeds/
│   ├── backlog.json          # curated repo list (38 entries)
│   └── backlog.draft.json    # work-in-progress draft
├── tests/                    # 88 tests
├── producer_config.toml
├── MODULE_2_ARCHITECTURE.md
├── PHASE_3_DESIGN.md
├── SHOW_BIBLE.md             # persona document (system prompt component)
└── TODO.md                   # current open items

activity_screen/
├── activity_screen/
│   ├── pipeline.py           # main loop (SSE subscriber + screenshot orchestrator)
│   ├── sse_client.py         # subscribes to /activity/segments
│   ├── screenshot.py         # Playwright launcher + page navigate + screenshot
│   ├── cache.py              # cache dir management with TTL
│   └── config.py
├── tests/                    # 8 tests
└── activity_config.toml

showrunner/                   # NEW (2026-05-22) — successor to script_producer
├── showrunner/
│   ├── autonomous_loop.py    # pipelined planner + pusher
│   ├── browser_director.py   # high-level browser orchestration
│   ├── browser_executor.py   # low-level Playwright ops
│   ├── browser_pipeline.py   # ties planning + execution
│   ├── browser_scout.py      # scout (research) ops
│   ├── llm_scene_planner.py  # Claude plans scenes (browser plan + narration + cues)
│   ├── commit_queue.py       # accepted scene queue
│   ├── buffer_policy.py      # draft / committed / runway buffer model
│   ├── scripted_show.py      # curated-demo path (vs autonomous)
│   ├── segment_plan.py       # scene data model
│   ├── idle_wander.py        # what to do when nothing's scheduled
│   ├── memory.py             # durable multi-day memory store
│   ├── event_log.py          # SQLite event audit
│   ├── cue_events.py         # CUE event router
│   ├── cues.py               # CUE schema (parallel to M2's)
│   ├── runtime.py            # process boot + lifecycle
│   ├── producer_client.py    # talks to M1 /producer/*
│   └── sse_client.py         # consumes /producer/words + /producer/session_clock
├── demo/, debug/, tools/     # demo scripts (run_scripted_show etc.)
├── tests/                    # 23 test files
└── DEMO_RUNBOOK.md
```

---

## Status of original [HANDOFF.md](HANDOFF.md) verification criteria

The 2026-05-20 HANDOFF was specifically about M2 Phase 1 verification. Those criteria:

- ✅ Both daemons up 15+ minutes — verified
- ✅ Scripts flowing producer → orchestrator → avatar — verified
- ✅ `corpus_fallback_alarm` fires — verified
- ✅ `byte_drift = 0` on every `session.append.ok` — verified
- ✅ Inter-append gap p99 dropped — implicit in subsequent runs; the batch fix landed
- ✅ User confirmed by-ear that the mid-word freezes are gone — pipeline is steady-state-stable as of multiple post-2026-05-20 runs

Phase 1 of M2 is effectively closed. The work since has been layering: captions, debug UI, CUE markers, external-producer mode, M3 integration. No phase formally opened or closed.

---

## When you come back

1. Read this doc top to bottom (you're doing it now).
2. Run `make`-style sanity check: `cd stream_orchestrator && uv run pytest -q`, same in `script_producer` and `activity_screen`. Should see **107 / 88 / 8** all green.
3. Open `http://127.0.0.1:8765/debug` to eyeball the timing if M1 is running.
4. Pick up whatever the user names next. Most likely candidates given current state:
   - Wire a real CUE consumer (browser automation or a richer activity surface beyond proof rectangles)
   - Build the HyperFrames trigger layer (PoC was proven this session)
   - Add the Twitch chat priority tier to M2
   - Production hardening / 24/7 soak / log review

**Don't claim phase done without live verification.** Tests passing alone doesn't close anything.
