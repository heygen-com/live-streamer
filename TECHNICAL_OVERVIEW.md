# Technical Overview — live-streamer

24/7 HeyGen avatar narrating a live Playwright browser show. Word-level timestamp sync via HeyGen's `/v3/avatar-realtime/{id}/words` SSE.

Standalone extraction from a HeyGen monorepo. Everything runtime-required is in this directory.

---

## Run

```bash
# Terminal 1 — M1 (HeyGen session manager + OBS browser sources)
cd stream_orchestrator
uv sync                                                 # one-time
cp .env.example .env && $EDITOR .env                    # HEYGEN_API_KEY
STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE=1 uv run python -m stream_orchestrator
# block until logs show:  supervisor.session_ready

# Terminal 2 — showrunner (LLM planner + Playwright)
cd showrunner
uv sync
uv run playwright install chromium                      # one-time
cp .env.example .env && $EDITOR .env                    # ANTHROPIC_API_KEY
uv run python -m tools.run_autonomous_loop --real-llm --headed --fullscreen --max-scenes 3 --timeout-sec 600

# Terminal 3 (optional) — debug UI
open http://127.0.0.1:8765/debug
```

**Test suites** (run in each subdir): `uv run pytest -q`
- `stream_orchestrator/` → 167 tests
- `showrunner/` → 896 tests (+7 opt-in `@pytest.mark.live` deselected)
- `chat_ingester/` → 87 tests
- `script_producer/` → 47 tests (subset of original)

**Total: 1,197 tests as of 2026-05-28.**

**Sanity checks** while running:
```bash
curl -s http://127.0.0.1:8765/healthz | jq                 # M1 + session snapshot
curl -N http://127.0.0.1:8765/activity/segments            # live CUE stream (SSE)
sqlite3 /tmp/showrunner_autonomous_loop.sqlite \
  "select type, segment_id, payload_json from event_log order by created_at desc limit 20"
```

**OBS sources** (point at the running M1):
- `http://127.0.0.1:8765/` — avatar wrapper, 1920×1080
- `http://127.0.0.1:8765/captions` — captions strip, 1920×220, position over avatar
- Window Capture of the Playwright Chrome window the showrunner spawns

---

## Components

```
                                      ┌─────────────────────────────────────────┐
                                      │            HeyGen Canary API             │
                                      │  (text in → audio + HLS video out)       │
                                      └─────┬───────────────────────────┬───────┘
                                            ▲                           │
                                            │ POST /text deltas         │ HLS stream
                                            │   via session.append_text │  + /words SSE
                                            │                           ▼
   ┌───────────────────────────┐        ┌──────────────────────────────────────┐
   │  showrunner               │ ─push─▶│       stream_orchestrator (M1)        │
   │                           │ segment │                                       │
   │ - LLM scene planner       │ direct_ │ - HeyGen Avatar Realtime v3 session  │
   │   (Claude → narration +   │ mode    │   lifecycle (create / poll / rotate) │
   │    browser plan + cues)   │         │ - Hot-swap HLS handoff on rotation   │
   │ - Buffer policy           │         │ - SessionClock (anchor store)        │
   │   (draft / committed /    │ marker_ │ - Placeholder feeder                 │
   │    runway tiers)          │ fired─▶│   safety net                          │
   │ - Browser director        │         │ - HTTP/SSE contract surface:         │
   │   (URL tiers, blockers)   │         │     GET  /             avatar wrap.  │
   │ - Browser executor        │         │     GET  /captions     word-by-word  │
   │   (Playwright ops)        │ ◀words──│     GET  /debug        eye-check     │
   │ - Browser pipeline        │ session_│     GET  /producer/words   SSE proxy │
   │   (subscribes /activity/  │ clock   │     GET  /producer/session_clock SSE │
   │    segments, dispatches   │         │     POST /producer/push_segment      │
   │    cues)                  │         │     POST /producer/direct_mode       │
   │ - word_tracker            │         │     POST /producer/marker_fired      │
   │   (cue scheduler)         │         │     GET  /activity/segments    SSE   │
   │ - Memory (multi-day)      │         │     POST /control/video_started      │
   │ - Commit queue + event log│         │                                      │
   └────────┬──────────────────┘         └──────────────────────────────────────┘
            │
            │ Playwright DOM (navigate/click/scroll/highlight/point/type/wait)
            ▼
   ┌─────────────────┐                    ┌──────────────────────────────────────┐
   │ visible Chrome  │ ───── capture ────▶│              OBS Studio              │
   │ window          │                    │   Scene:                             │
   │ (the audience   │                    │     · Chrome window (main)           │
   │  watches this)  │                    │     · avatar wrapper (corner)        │
   │                 │                    │     · captions overlay (lower 3rd)   │
   └─────────────────┘                    └──────────────────────────────────────┘
```

| Dir | Role | Process? |
|---|---|---|
| [`stream_orchestrator/`](stream_orchestrator/) | HeyGen session lifecycle + HTTP/SSE contract surface. Frozen except [http_server.py](stream_orchestrator/stream_orchestrator/http_server.py) and bug fixes. | yes |
| [`showrunner/`](showrunner/) | LLM scene planner → browser_executor (Playwright) + word_tracker (cue scheduler). | yes |
| [`script_producer/`](script_producer/) | Library import only. 5 files used by showrunner: `word_tracker.py`, `markers.py`, `cues.py`, `config.py`, `persistence.py`. Full M2 daemon was dropped. | no |

Dropped from the extraction: `activity_screen/` (M3 PNG screenshotter, unused), full M2 daemon (Claude scripts, GitHub fetcher, tier router, prompts, seeds), HeyGen monorepo source (`movio/`, `heygen/`, `lib/`).

---

## Sync math (the load-bearing part)

Three clocks. One bridge.

| Clock | Source | Stops on stall? |
|---|---|---|
| Media timeline (seconds) | HeyGen emitter sets `word.start`/`word.end` per word | n/a (server) |
| Player position (seconds) | Browser `<video>.currentTime` | yes |
| Wall clock (ms) | `Date.now()` | no |

**The bridge** ([wrapper.html](stream_orchestrator/stream_orchestrator/wrapper.html), sampled every 250 ms + on `playing`/`waiting`):

```
wall_t0_ms = Date.now() − video.currentTime × 1000
```

Meaning: "wall-clock moment at which media-position 0 played." POSTed to M1 → broadcast via `/producer/session_clock` SSE.

**Cue fire time**:
```
fire_wall_ms = wall_t0_ms + word.start × 1000
```

At `fire_wall_ms`, POST `/producer/marker_fired` → broadcast via `/activity/segments` SSE → browser_pipeline performs the Playwright op.

**Why this works**: both `word.start` and `currentTime` are on the same axis. Anchor = the map to wall clock. Stalls freeze `currentTime`; re-anchor 250 ms later shifts `wall_t0` forward by the stall amount.

**Pipeline latency** (canary, measured): ~9-12 s from M1's `session.append_text()` → audible in HLS player. Made of: Redis XREAD (~0.2s) + TTS (1-3s) + inference (3-5s per 3.5s chunk) + KVS fragment + HLS segment + player buffer (~2s).

---

## Data flow for one CUE marker

LLM authors `[CUE: {"op":"navigate","target":"https://github.com/foo/bar","lead_ms":0}]` inside scene narration.

| # | Step | Where |
|---|---|---|
| 1 | showrunner pushes scene | `POST /producer/push_segment` with `{script, markers, segment_id}` |
| 2 | M1 forwards script to HeyGen | `session.append_text()` → `POST /v3/avatar-realtime/{id}/text` |
| 3 | M1 stores markers | `ActivityState` keyed by `segment_id` |
| 4 | HeyGen emitter runs TTS, publishes word events | Redis stream → `/v3/avatar-realtime/{id}/words` SSE |
| 5 | M1 proxies word events | `/producer/words` SSE (adds `swap` event on rotation) |
| 6 | showrunner's word_tracker matches markers to words by char_offset | [word_tracker.py](script_producer/script_producer/word_tracker.py) |
| 7 | Computes `fire_wall_ms`, schedules `asyncio.sleep` | same file, search `scheduled_wall_ms` |
| 8 | At fire time, POSTs to M1 | `/producer/marker_fired` |
| 9 | M1 fans out via SSE | `/activity/segments` |
| 10 | browser_pipeline executes the Playwright op | [browser_pipeline.py](showrunner/showrunner/browser_pipeline.py) |

---

## 5 invariants that have to hold for cues to fire on the spoken word

| # | Invariant | Status |
|---|---|---|
| 1 | Emitter's `word.start` is accurate | ✅ HeyGen's responsibility, stable |
| 2 | `<video>.currentTime` is the real HLS playhead | ✅ |
| 3 | Anchor is fresh (re-sampled recently) | ✅ 250 ms + event-driven |
| 4 | Canary's pipeline keeps up (runway stays positive) | ⚠️ improved by disabling M1 paused keepalive; still needs live verification |
| 5 | word_tracker uses *latest* anchor at fire time, not at schedule time | ❌ uses precomputed `asyncio.sleep` — P2 |

When 4 or 5 fails, cues fire while the avatar is still speaking earlier content. Both are unfixed.

---

## Open problems

> **The P0–P5 problems below describe the SYNC LAYER** (HeyGen audio + player clock + cue marker pipeline) and remain accurate. For the **CONTENT layer** (episode authoring, transition cues, chat consumption, leaderboard, anti-repeat — Plans 1–8 + §7+§8), see the latest entry in [CHANGELOG.md](CHANGELOG.md) and the current "open work" section of [PLAN.md](PLAN.md).

### P0 — Pipeline overcommit. MITIGATED, NEEDS LIVE VERIFICATION.

`runway_sec` goes negative. Audio in the player lags the global media timeline by 10-50 s. Cues fire on the global timeline. Mismatch visible.

Concrete trigger from a real run: M1 pushed 124 s of text in 130 s of wall time (49 s scene + 7×6.4 s keepalives). Canary delivered audio at real-time rate, so 51 s of text was queued ahead of where the player actually was. Cues for words at media=86 s fired when the player was at media=~70 s.

Current mitigation: in external-producer mode, a paused M1 feeder now sends **no** keepalive speech. If showrunner stops pushing, the HeyGen session may idle out instead of M1 growing a stale speech queue.

| File | What |
|---|---|
| [`stream_orchestrator/stream_orchestrator/feeder.py:59-99`](stream_orchestrator/stream_orchestrator/feeder.py#L59) | Paused external-producer mode waits only; no text append |
| [`stream_orchestrator/config.toml`](stream_orchestrator/config.toml) | Keepalive knobs removed; `seed_text` is the only M1-owned speech in external mode |

Mitigation candidate: backpressure in `session.append_text` — refuse pushes when `runway_sec < -5`. Untried.

### P1 — Pusher deadlock on failed/skipped CUEs. FIXED IN THIS REPO.

[`autonomous_loop.py`](showrunner/showrunner/autonomous_loop.py) pusher waited for `_wait_until_in_flight_clear()` before pushing scene N+1. `_in_flight[N]` only cleared when `_count_browser_actions(N)` reached `target_actions`. The counter ignored ERROR events from skipped/failed CUEs → segments with any blocked CUE deadlocked forever.

Triggered when [`browser_director.py:detect_blockers()`](showrunner/showrunner/browser_director.py#L440) substring-matched "Sign in" on github.com → flagged AUTH_WALL → SWITCH_SOURCE → all subsequent CUEs in segment skipped.

Two fixes landed:

| File:line | Change |
|---|---|
| [`browser_director.py:254-263`](showrunner/showrunner/browser_director.py#L254) | `is_real_gate` logic. AUTH_WALL only blocks on non-GREEN tier. PAYWALL still blocks on all tiers. |
| [`autonomous_loop.py:572-602`](showrunner/showrunner/autonomous_loop.py#L572) | `_count_browser_actions` now counts ERROR events with `marker_type=CUE` as resolved outcomes too. |

Regression tests:
- `showrunner/tests/test_browser_director.py::test_assess_ignores_auth_wall_on_green_tier_sites`
- `showrunner/tests/test_browser_director.py::test_assess_still_blocks_paywall_on_green_tier`
- `showrunner/tests/test_autonomous_loop.py::test_browser_action_counter_includes_failed_and_skipped_cues`

### P2 — Stale anchor on scheduled cue fires. UNFIXED.

word_tracker computes `fire_wall_ms` once per word event, calls `asyncio.sleep`. If wrapper re-anchors before fire time, the scheduled sleep doesn't notice. Cue fires at the old wall_t0's prediction; reality has moved.

Fix pattern: mirror what captions does. Don't precompute. On every tick (rAF or async loop), recompute `playerT = (now - latest_anchor.wall_t0) / 1000`, fire any pending word whose `start <= playerT`.

| File | What to change |
|---|---|
| [`script_producer/script_producer/word_tracker.py`](script_producer/script_producer/word_tracker.py) | Search `scheduled_wall_ms`. Replace per-word `asyncio.sleep` with shared pending queue + 50ms tick loop reading `latest_anchor`. |
| [`stream_orchestrator/stream_orchestrator/captions.html`](stream_orchestrator/stream_orchestrator/captions.html) | Reference implementation. Search `tickRender`, `pendingQueue`. |

Worst-case observed error: ~250 ms (one anchor sample interval). Not visible alone, but compounds with P0.

### P3 — Keepalive interjects mid-stream. REMOVED.

M1 no longer pushes `keepalive_text` while the feeder is paused for external-producer mode. Showrunner owns all speech after `seed_text`; silence can terminate the HeyGen session if showrunner stalls too long.

| File | What |
|---|---|
| [`feeder.py:59-99`](stream_orchestrator/stream_orchestrator/feeder.py#L59) | paused branch waits without appending |
| [`config.toml`](stream_orchestrator/config.toml) | keepalive knobs removed |

### P4 — Substring blocker detection is brittle. PARTIAL FIX.

[`browser_director.py:440`](showrunner/showrunner/browser_director.py#L440) `detect_blockers` matches substrings on visible page text:

```python
if _has_any(haystack, ("sign in", "log in", ...)):    blockers.append(AUTH_WALL)
if _has_any(haystack, ("cookie", "consent", ...)):    blockers.append(COOKIE_BANNER)
if _has_any(haystack, ("captcha", ...)):              blockers.append(CAPTCHA)
```

False positives: any tutorial mentioning "sign in", any page with "cookie" in footer, any README mentioning auth.

P1 fix made AUTH_WALL on green-tier non-blocking. CAPTCHA/BOT_WALL still block universally; that's correct. Real fix: DOM inspection (`page.locator("[role=dialog][aria-modal]")` or z-index > N + page-covering element). Not done.

### P5 — `seed_text` re-fires on every session rotation. UNFIXED.

Sessions cap at ~3600 s server-side. M1 rotates seamlessly but re-fires `seed_text` (the long warmup phrase) once per rotation. Sounds like reset every hour.

| File | What |
|---|---|
| [`config.toml:24`](stream_orchestrator/config.toml#L24) | `seed_text` literal — ~30 s of speech |
| [`supervisor.py`](stream_orchestrator/stream_orchestrator/supervisor.py) | `_open_session()` passes `seed_text` to canary on every create |

---

## File map

### Sync

| What | Where |
|---|---|
| Anchor sample (browser-side) | [`wrapper.html`](stream_orchestrator/stream_orchestrator/wrapper.html), search `ANCHOR_RESAMPLE_MS = 250`, `captureAndPostAnchor` |
| Anchor store (server-side) | [`session_clock.py`](stream_orchestrator/stream_orchestrator/session_clock.py) |
| Anchor broadcast SSE | [`http_server.py`](stream_orchestrator/stream_orchestrator/http_server.py), search `/producer/session_clock` |
| Cue scheduler (consumes `/producer/words`, schedules fires) | [`script_producer/script_producer/word_tracker.py`](script_producer/script_producer/word_tracker.py) |
| Captions renderer (good rAF reference) | [`captions.html`](stream_orchestrator/stream_orchestrator/captions.html) |

### Showrunner internals

| What | Where |
|---|---|
| Buffer policy: `draft_low=120s`, `committed_target=45s`, `heygen_push_below=25s`, `heygen_target_high=35s` | [`buffer_policy.py`](showrunner/showrunner/buffer_policy.py) |
| Planner / pusher / watcher orchestration | [`autonomous_loop.py`](showrunner/showrunner/autonomous_loop.py) |
| LLM scene planner (calls Claude) | [`llm_scene_planner.py`](showrunner/showrunner/llm_scene_planner.py) |
| CUE consumer (subscribes to `/activity/segments`, dispatches to executor) | [`browser_pipeline.py`](showrunner/showrunner/browser_pipeline.py) |
| URL tier classification + blocker detection | [`browser_director.py:217-263`](showrunner/showrunner/browser_director.py#L217) |
| Playwright wrapper (navigate/click/scroll/highlight/point/type/wait) | [`browser_executor.py`](showrunner/showrunner/browser_executor.py) |
| CUE payload schema (op + target + value + lead_ms) | [`showrunner/showrunner/cues.py`](showrunner/showrunner/cues.py) and [`script_producer/script_producer/cues.py`](script_producer/script_producer/cues.py) — yes, two copies; cleanup TODO |
| Durable multi-day memory | [`memory.py`](showrunner/showrunner/memory.py) |
| Event log (SQLite at `/tmp/showrunner_autonomous_loop.sqlite`) | [`event_log.py`](showrunner/showrunner/event_log.py) |

### M1 pacing

| What | Where |
|---|---|
| Placeholder feeder | [`feeder.py`](stream_orchestrator/stream_orchestrator/feeder.py). In external-producer mode, paused means no M1-owned speech. |
| Runway estimator | [`pacing.py`](stream_orchestrator/stream_orchestrator/pacing.py) |
| Session lifecycle + recovery | [`supervisor.py`](stream_orchestrator/stream_orchestrator/supervisor.py) |
| HeyGen API client | [`client.py`](stream_orchestrator/stream_orchestrator/client.py) |
| Config knobs (every threshold) | [`config.toml`](stream_orchestrator/config.toml) |

### HTTP / SSE contract surface

Single source of truth, every endpoint is listed in the docstring at the top:
[`http_server.py`](stream_orchestrator/stream_orchestrator/http_server.py)

| Endpoint | Direction |
|---|---|
| `GET /` | wrapper page (HTML) |
| `GET /captions` | captions OBS source |
| `GET /debug` | debug eye-check page |
| `GET /control/sessions` | SSE — session rotation events |
| `POST /control/video_started` | wrapper → M1 anchor POST |
| `GET /producer/runway` | runway snapshot |
| `GET /producer/words` | SSE — proxied word events |
| `GET /producer/session_clock` | SSE — anchor broadcast |
| `POST /producer/append` | M2-style script submit (legacy) |
| `POST /producer/push_segment` | showrunner-style direct push |
| `POST /producer/direct_mode` | toggle external producer mode (pauses placeholder feeder) |
| `POST /producer/marker_fired` | word_tracker → M1 marker fire |
| `GET /activity/segments` | SSE — marker fan-out to browser_pipeline |

### Canary-side reference (NOT in this repo)

These are in the HeyGen monorepo, cited only for context when debugging server behavior:
- `movio/api_service/app/api_types/avatar_realtime_v3_dto.py` — request/response shapes
- `heygen/temporal/activity/avatar_realtime_emitter.py` — TTS → word timestamps
- `lib/streaming/client.py` — HLS URL builder, uses `PlaybackMode=LIVE_REPLAY`

---

## Knobs that matter

| Knob | Default | File | What it controls |
|---|---|---|---|
| `ANCHOR_RESAMPLE_MS` | 250 ms | [wrapper.html](stream_orchestrator/stream_orchestrator/wrapper.html) | How often the browser POSTs a fresh anchor. Lower = less drift, more requests. |
| `seed_text` | ~30 s of speech | [config.toml:24](stream_orchestrator/config.toml#L24) | First text sent to HeyGen on session create. Re-fires on every rotation (P5). |
| `max_silent_sec` | 15.0 | [config.toml:107](stream_orchestrator/config.toml#L107) | Pre-condition for runway-exhaustion trigger. |
| `target_low_sec` / `target_high_sec` | 30 / 45 | [config.toml:91-93](stream_orchestrator/config.toml#L91) | M1's runway pacing band (legacy M2 path). |
| `bootstrap_timeout_sec` | 180 | [config.toml:114](stream_orchestrator/config.toml#L114) | Wait for `status=streaming` before declaring failure. |
| `max_consecutive_bootstrap_failures` | 3 | [config.toml:74](stream_orchestrator/config.toml#L74) | Process exits 1 after this many fails. |
| `heygen_push_below_sec` | 20.0 | [buffer_policy.py:31](showrunner/showrunner/buffer_policy.py#L31) | Showrunner's normal pusher gate. Pushes when runway falls below. |
| `producer_silence_force_push_sec` | 25.0 | [buffer_policy.py:33](showrunner/showrunner/buffer_policy.py#L33) | Force-push next ready segment before canary's 30s producer-idle timeout. |
| `committed_target_sec` | 45.0 | [buffer_policy.py:29](showrunner/showrunner/buffer_policy.py#L29) | Showrunner's committed queue target. |
| `draft_low_sec` | 120.0 | [buffer_policy.py:28](showrunner/showrunner/buffer_policy.py#L28) | Showrunner's planner-ahead target. |

---

## Glossary

- **anchor**: `(wall_t0_ms, sampled_at_wall_ms, currentTime)`, posted every 250 ms.
- **runway**: M1's estimated seconds of text-time pushed ahead of real-time. Negative = overcommitted.
- **CUE marker**: `[CUE: {op, target, value?, lead_ms?}]` inline in narration. Ops: `navigate`, `click`, `scroll`, `highlight`, `point`, `type`, `wait`.
- **scene** / **segment**: ~30 s LLM-planned chunk = narration + browser plan + cues. Used interchangeably.
- **committed queue**: scenes LLM-approved, sitting in showrunner SQLite, waiting for runway gate.
- **green/yellow/red tier**: director's URL trust classification. Green = whitelist (github, wikipedia). Yellow = unknown → read-only. Red = banned (paypal, social).
- **canary**: HeyGen API endpoint we point at, `api-canary.heygen.com`.
- **M1/M2/M3**: original monorepo module numbering. M1 = `stream_orchestrator`. M2 = `script_producer` (minimal slice survives). M3 = `activity_screen` (dropped).

---

## Asks

1. **P0 live verification**. With paused keepalive removed, rerun a real canary show and confirm runway no longer goes negative during showrunner stalls.
2. **P2 fix**. Port the rAF/tick pattern from [captions.html](stream_orchestrator/stream_orchestrator/captions.html) into [word_tracker.py](script_producer/script_producer/word_tracker.py). Suggested: shared `latest_anchor` + 50ms tick loop reading pending queue.
3. **P4 fix**. DOM-based blocker detection instead of substring. Right Playwright API for "modal blocking interaction now"? `page.locator("[role=dialog][aria-modal=true]:visible")`? z-index heuristic?
4. **Architecture critique**. Showrunner pushes atomic 30s scenes. Caption lookahead = 30s. Worth refactoring to stream sentence-by-sentence within a scene? See [STATUS.md](STATUS.md).
5. **Cleanup**. Merge `word_tracker.py` + `markers.py` into `showrunner/`, drop `script_producer/`. Mechanical, ~1-2h.

---

*Last verified 2026-05-22 against this standalone repo: 115 + 152 + 33 tests passing, all file/line references checked. See [STATUS.md](STATUS.md) for changelog, [README.md](README.md) for quick-start, [HANDOFF.md](HANDOFF.md) for original M2 verification context.*
