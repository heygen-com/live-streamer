# Module 1 — Session Orchestrator (architecture sketch)

> Status: **draft — awaiting signoff**. Do not start implementation until the user signs off explicitly.

This document is the design contract for the session orchestrator. Scope is exactly what `MODULE_1_BRIEF.md` describes — open `text_stream` sessions, hand HLS to OBS via a hot-swappable wrapper page, keep the stream alive with placeholder text, rotate before max_session_time, recover from session death. Module 2 (LLM script producer) and Module 3 (activity-screen + word sync) are explicitly out of scope and no hooks are pre-built for them.

API source citations below refer to files in this repo, not to anything in `ai-twitch-streamer/` (which is not read or referenced).

---

## 1. Confirmed API contract

All facts here were read out of source.

| Concern | Value | Source |
|---|---|---|
| Base URL | `https://api-canary.heygen.com` | user-supplied |
| Auth header | `x-api-key: $HEYGEN_API_KEY` | `movio/api/decorators/authentication/api_key.py:19` |
| Create session | `POST /v3/avatar-realtime` body `{type:"text_stream", avatar_id, voice_id, text}` — `text` `min_length=1` | `movio/api_service/app/api_types/avatar_realtime_v3_dto.py:34-51` |
| Create response | `201 {"data":{"stream_id":"..."}}` | controller `:37-61`, response wrapper `movio/model/response.py:90-104` |
| Get status | `GET /v3/avatar-realtime/{stream_id}` → `{"data":{"stream_id","status","hls_url"?,"error_message"?,"end_reason"?}}` | service `:563-656`, DTO `:72-92` |
| Status values | `pending` \| `streaming` \| `completed` \| `error` | DTO `:76` |
| HLS URL appears | only when KVS warm AND workflow is `RUNNING` → service returns `status:"streaming"` with rewritten host `stream.heygen.com` | service `:545-560`, `:621-648` |
| Append text | `POST /v3/avatar-realtime/{stream_id}/text` body `{delta, final:bool}` → `202 {"data":{"ok":true,"buffered_bytes":N}}` | controller `:120-140`, DTO `:95-122` |
| `final:true` semantics | empty delta allowed; subsequent POSTs return 410 | DTO `:107-115`, service `:471-476` |
| Idle finalize rule | `idle_for >= idle_timeout(=30s) AND audio_runway_sec <= 1.0` — **both** | emitter `:1001` |
| Max session time | 3600s default; can be lower in production via Nacos config | model `:13`, service `:166-216` |
| Photo avatars only | non-photo → 400 `INVALID_PARAMETER` | service `:328-333` |
| Create rate limit | 10/sec | controller `:42` |
| Server `buffered_bytes` | monotonic `INCRBY` of every byte ever posted — **not** a runway gauge | text_stream `:93` |
| Speech-rate constant | `_SPEECH_UNITS_PER_SEC = 2.5` (words/sec Latin, chars/sec CJK) | emitter `:65` |

---

## 2. Process layout

One Python process, asyncio. Single event loop. No threads except `httpx`'s internal connection pool.

```
$ python -m stream_orchestrator               (main entrypoint)
│
├── HttpServer task              uvicorn + FastAPI on 127.0.0.1:8765
│     ├── GET  /                 serves the static hls.js wrapper page
│     ├── GET  /current_hls      returns {hls_url, session_id, version} for the page to poll
│     └── GET  /healthz          returns supervisor snapshot for ops
│
└── SessionSupervisor task       owns lifecycle, never returns until SIGINT
      ├── _bootstrap()           open session 0, wait for streaming, expose HLS
      ├── _main_loop()           runs forever
      │     ├── PlaceholderFeeder (one per active session)  — pacing + HTTP appends
      │     ├── StatusPoller     (one per active session)   — GET status every 5s
      │     └── Rotator          (spawned at T - 30s)       — opens next, swaps, finals old
      └── _on_session_death()    invoked on observed error / unexpected completion
```

Why one supervisor + child tasks (instead of separate process per session): rotation needs the page-swap point to be atomic from the wrapper page's perspective, and that's easiest when one in-process object owns `current_hls_url`. Multiple processes would need IPC and we'd write race-prone code for no real benefit.

Why FastAPI (not bare aiohttp or Flask): the brief already chose it, and it's the right shape for a v2 SSE notify path if we ever swap polling for push.

---

## 3. Task ownership

```
SessionSupervisor
│
├── owns: active_session: SessionState
│         next_session:   SessionState | None
│         current_hls_url: str | None       <- read by HTTP route /current_hls
│         hls_version: int                  <- bumped on every swap
│
└── child tasks (asyncio.create_task)
    ├── feeder_task   (PlaceholderFeeder.run)
    ├── poller_task   (StatusPoller.run)
    └── rotator_task  (Rotator.run, only during T-30..T)
```

Rule: `SessionSupervisor` is the only object that mutates `active_session`, `next_session`, `current_hls_url`. Child tasks signal back via `asyncio.Queue`s (one event queue owned by the supervisor). They never reach across to each other.

Cancellation: when a session dies or we swap, the supervisor cancels its associated feeder and poller, awaits them with `asyncio.wait()` (with a 2s grace), and only then drops the `SessionState`. No fire-and-forget cancels.

Backpressure / pacing: lives **inside** `PlaceholderFeeder` (a single `asyncio.sleep` loop, no queues). Append is synchronous-await — we never have more than one in-flight append per session.

---

## 4. State model

### 4.1 In-memory (`SessionState` dataclass)

```python
@dataclass
class SessionState:
    stream_id: str
    started_at_monotonic: float
    started_at_wall: datetime                       # for logs only
    streaming_observed_at_monotonic: float | None   # set when first GET returns status="streaming"
    last_status: str                                # "pending" | "streaming" | "completed" | "error"
    last_status_at_monotonic: float
    end_reason: str | None                          # populated only when status flips to "completed"

    # Producer-side pacing bookkeeping
    cumulative_speech_seconds: float = 0.0          # sum of _estimate_audio_seconds(delta) for all deltas
    bytes_pushed_by_us: int = 0                     # sum of len(delta.encode("utf-8")) for all deltas
    last_server_buffered_bytes: int = 0             # last value returned by /text — audit only

    # Session end management
    max_session_time_sec: int = 3600                # from config; rotation triggers at this minus rotation_lead
    rotation_lead_sec: int = 30                     # from config
    finalized: bool = False                         # set when we POST final:true
```

### 4.2 SQLite (`state.db`)

Schema (minimum, one table; expand only if needed):

```sql
CREATE TABLE IF NOT EXISTS sessions (
    stream_id          TEXT PRIMARY KEY,
    started_at         TEXT NOT NULL,              -- ISO-8601 UTC
    ended_at           TEXT,                       -- ISO-8601 UTC, null until end
    end_reason         TEXT,                       -- our observed termination reason
    status_history     TEXT NOT NULL DEFAULT '[]', -- JSON array of {at, status}
    total_bytes_pushed INTEGER NOT NULL DEFAULT 0,
    total_speech_sec   REAL NOT NULL DEFAULT 0.0,
    rotation_index     INTEGER NOT NULL            -- 0 for first session, 1 for first rotation, ...
);
```

Writes:
- On create: insert row.
- On every observed status change: append to `status_history`, update `ended_at`/`end_reason` if terminal.
- Periodically (every 30s): update `total_bytes_pushed` and `total_speech_sec`.

This DB is **observability**, not state recovery. The orchestrator is allowed to lose all session state on crash — the brief says recovery means "log it, open a new session, resume placeholder feed."

---

## 5. Pacing math (the runway estimator)

Per the user-confirmed read of `buffered_bytes`:

```python
SPEECH_UNITS_PER_SEC = 2.5    # mirror of emitter constant — single source elsewhere if it changes

def _estimate_audio_seconds(text: str) -> float:
    # Same formula as movio/api_service/app/service/avatar_realtime_v3.py:49-72
    # Words / 2.5 for Latin; non-space chars / 2.5 for CJK-dominant text.
    ...

def runway_sec(state: SessionState, now_mono: float) -> float:
    if state.streaming_observed_at_monotonic is None:
        # Warming up — no playback yet. Treat all generated audio as runway,
        # capped at WARMUP_PUSH_CAP_SEC so we don't dump the whole corpus
        # before HLS is even up.
        return state.cumulative_speech_seconds
    elapsed = now_mono - state.streaming_observed_at_monotonic
    return state.cumulative_speech_seconds - elapsed
```

`audio_clock_started_at` = `streaming_observed_at_monotonic` = the wall-monotonic timestamp when GET status first returned `streaming`. This is an **upper bound** on real playback start (KVS warm-up means audio plays a bit later than HLS-URL availability). Using the upper bound means our `runway_sec` estimate is **biased low**, which is the safe direction — we'll over-feed slightly rather than starve the session.

Bands (configurable):

| State | Action |
|---|---|
| `runway_sec < TARGET_LOW_SEC` (default 30) | Push next placeholder sentence immediately. |
| `TARGET_LOW_SEC ≤ runway_sec ≤ TARGET_HIGH_SEC` (default 45) | Sleep `0.5s`, recheck. |
| `runway_sec > TARGET_HIGH_SEC` | Sleep `min(runway_sec - TARGET_HIGH_SEC, 5.0)`, recheck. |

Warm-up cap: `WARMUP_PUSH_CAP_SEC` = 60. Before `streaming_observed_at_monotonic` is set, we push up to 60 estimated speech-seconds and then wait. This protects against shoving the entire placeholder corpus into a session that's still cold.

Audit log: after every append, log `bytes_pushed_by_us` vs `last_server_buffered_bytes`. Equal = pipe is intact. Persistent drift = something's wrong (Redis trim, retries, etc.) — flag in logs, do not auto-correct.

---

## 6. Placeholder corpus

- File: `placeholder_corpus.txt` in the package, path is configurable via `placeholder_corpus_path` in `config.toml`.
- Format: paragraphs separated by lines containing exactly `---`. Inside a paragraph, prose is split into sentences by the same regex the emitter uses (`[.!?。！？；;]+\s*|\n+`) so our boundaries match TTS boundaries.
- Loop: shuffle paragraphs once at startup, iterate forever. Each iteration's unit-of-push is one sentence.
- Content rules: public-domain prose only; no URLs, no proper nouns, no anything specifically off-brand. The corpus committed in v1 is short (a few hundred sentences) and we can grow it later.
- Brand-safety property: since text is committed in-repo and reviewed once, the avatar will only ever say what we wrote. There's no LLM in Module 1.

---

## 7. Wrapper page ↔ orchestrator protocol

### Page (`wrapper.html`, served at `GET /`)

- Loads hls.js via `<script src="https://cdn.jsdelivr.net/npm/hls.js@latest">`.
- Creates one `<video>` element and one `Hls()` instance.
- Polls `GET /current_hls` every **1s**.
- Tracks `{session_id, version}` locally. On change, calls:
  ```js
  hls.detachMedia(); hls.loadSource(newUrl); hls.attachMedia(video); video.play();
  ```
- Shows a small overlay status indicator (current `session_id` short-hash) for debugging — toggleable via `?debug=1` query param.
- Audio: must be `<video muted="false" autoplay playsinline>` so OBS Browser Source captures it. OBS-side, the source needs "Control audio via OBS" enabled.

### Orchestrator HTTP

- `GET /current_hls` → `{"session_id": "<uuid>", "hls_url": "<rewritten kvs url>", "version": N}` — `version` starts at 0 and increments on every swap. Returns 503 + empty body if no session is currently streaming.
- `GET /healthz` → `{"current": {...SessionState minus internals}, "next": {...} | null, "uptime_sec": ...}`
- No write endpoints. The wrapper page never tells the orchestrator anything.

Polling at 1s = max latency of session-N+1 visibility is ~1s, which fits inside the "≤2s audio cut" v1 budget.

### Why polling, not WebSocket / SSE

Polling is the simplest mechanism that meets the latency budget. WebSocket/SSE would require reconnection logic on both sides for ~zero benefit at this poll frequency. The brief explicitly authorized polling for v1.

---

## 8. Rotation timing

```
              ←──────────── session N lifetime ────────────→
       T=0                                          T=max-30  T=max
       │                                            │         │
       │ ── POST create N (seed text) ─►            │         │
       │                                            │         │
       │ ── GET status (loop, ~500ms→2s) ──►        │         │
       │      until status="streaming" (HLS up)     │         │
       │                                            │         │
       │ ── streaming_observed_at_monotonic set ──► │         │
       │ ── /current_hls now returns N's URL ─────► │         │
       │                                            │         │
       │ ── PlaceholderFeeder.run() on N ──────────►│         │
       │      (loop: push, sleep, push, sleep …)    │         │
       │                                            │         │
       │                                            T = max-30: Rotator fires
       │                                            │
       │                            ├── POST create N+1 ────────►
       │                            ├── GET status N+1 (loop)
       │                            │      until streaming (~5-15s)
       │                            ├── bump version, update current_hls → N+1
       │                            │       (wrapper page swaps within 1s poll)
       │                            ├── POST /text on N with {delta:"", final:true}
       │                            ├── cancel feeder_N, poller_N
       │                            ├── PlaceholderFeeder.run() on N+1
       │                            └── active_session = N+1; next_session = None
```

Constants (configurable):
- `max_session_time_sec` = 3600 (config; matches workflow default)
- `rotation_lead_sec` = 30 (config; brief value)
- Status poll cadence during HLS warmup: `[500ms, 750ms, 1.0s, 1.5s, 2.0s, ...]` capped at 2s; warmup timeout 60s
- Status poll cadence during steady-state: 5s

If session N+1 hasn't reached `streaming` within `rotation_lead_sec`, we keep both sessions open and keep pushing placeholder to N. The brief allows a 1–2s cut at the boundary, and that boundary happens at T+max, not at T+max-30. If N+1 still isn't ready by T+max-2, we accept a longer cut and swap anyway when it does come up.

---

## 9. Failure modes

| Event | Detection | Recovery |
|---|---|---|
| Network blip on append (transient 5xx, timeout) | `httpx` raises | Exponential retry: 3 attempts at 0.5s/1s/2s. If all fail, treat as session-dead and trigger `_on_session_death`. |
| Append returns 410 (input closed) | response status | Session is dead. Cancel feeder. Open new session N+1 immediately (out-of-cycle rotation). Swap. Continue. |
| Append returns 404 (session not found) | response status | Same as 410. |
| Append returns 4xx other | response status | Log, exit with code 1. This is a programmer error. |
| Status flips to `error` | poller observes | Log full status payload. `_on_session_death` with reason `"observed_error"`. |
| Status flips to `completed` before T+max-2 | poller observes | Same: `_on_session_death` with reason `"unexpected_completion"`. Read `end_reason` from payload (`idle_timeout` = our pacing failed; `final_marker` = something else POSTed final, suspect external interference). |
| Status never flips to `streaming` within 60s of create | bootstrap timeout | Bounded create-retries (3). After all fail, exit code 1 with logs. |
| KVS warm-up flake (status briefly returns `streaming` then `pending`) | poller observes | Tolerate one flap. Only treat as death on second non-streaming observation. |
| Wrapper page can't reach orchestrator | not detected here | Page shows static error banner. Orchestrator unaffected. |
| Orchestrator process crash | OS-level | Out of scope for Module 1. Brief says "recovers from unexpected session death" — process-level supervision belongs to systemd or similar, set up at deploy time. |

`_on_session_death`:
1. Cancel feeder and poller for the dead session, await.
2. Log full death context (last status payload, runway at death, cumulative bytes, end_reason).
3. Write SQLite end_reason and ended_at.
4. Open a fresh session N+1 immediately. The new session is a normal session, not a rotation — it just inherits the placeholder loop's position.
5. Once N+1 is `streaming`, expose its HLS via `/current_hls` (version bumps). The wrapper page swaps within 1s.

This gives roughly a 5–15s outage window per crash, well under the "~15s" the brief specifies.

---

## 10. Logging

Two sinks:

1. **Stdout** — human-readable, INFO level by default, configurable via `LOG_LEVEL` env var. Format: `<ISO-time> <level> <event_name> key=val key=val ...`.
2. **Rotating file** — `logs/orchestrator.log`, `logging.handlers.TimedRotatingFileHandler` with daily rotation, 14 days retention. Same format.

Required events (each gets its own `event_name`):
- `session.create.request` / `session.create.ok` / `session.create.error`
- `session.status.observed` (every poll, with status delta only — don't log every "still streaming")
- `session.streaming.first_observed`
- `session.append.ok` (with `delta_chars`, `speech_sec_estimated`, `runway_sec_after`, `server_buffered_bytes`)
- `session.append.error` (with response body)
- `session.death` (with reason, last_status, end_reason)
- `rotation.start` / `rotation.next_streaming` / `rotation.swap` / `rotation.complete`
- `wrapper.hls_request` (every GET /current_hls — DEBUG only)

INFO-level audit summary every 60s: current session age, runway, cumulative bytes, sessions-since-startup count.

---

## 11. Module layout

```
stream_orchestrator/
├── ARCHITECTURE.md          (this file)
├── pyproject.toml           (uv-managed; deps: httpx, fastapi, uvicorn, tomli, tomli-w?)
├── config.toml              (api_base_url, api_key_env_var, avatar_id, voice_id,
│                             wrapper_server_host, wrapper_server_port, log_dir,
│                             placeholder_corpus_path, max_session_time_sec, rotation_lead_sec,
│                             target_low_sec, target_high_sec, warmup_cap_sec)
├── placeholder_corpus.txt   (public-domain prose, --- separators)
├── state.db                 (SQLite — gitignored)
├── logs/                    (gitignored)
├── stream_orchestrator/
│   ├── __init__.py
│   ├── __main__.py          (entrypoint: parses config, sets up logging, runs main loop)
│   ├── config.py            (TOML loader + dataclass)
│   ├── client.py            (httpx wrapper for the 3 API endpoints + retries)
│   ├── pacing.py            (_estimate_audio_seconds, runway_sec, pacing decision)
│   ├── corpus.py            (loads + iterates the placeholder corpus, sentence-segmented)
│   ├── session.py           (SessionState dataclass + lifecycle helpers)
│   ├── supervisor.py        (SessionSupervisor — the main loop)
│   ├── feeder.py            (PlaceholderFeeder)
│   ├── poller.py            (StatusPoller)
│   ├── rotator.py           (Rotator)
│   ├── http_server.py       (FastAPI app: /, /current_hls, /healthz)
│   ├── wrapper.html         (static HTML — hls.js + 1s poll)
│   ├── persistence.py       (SQLite sessions table)
│   └── logging_setup.py     (stdout + rotating file)
└── tests/
    ├── test_pacing.py       (runway math edge cases)
    ├── test_rotator_timing.py (rotation trigger logic)
    └── test_corpus.py       (sentence segmentation, looping)
```

Tests cover **only** the pacing math and rotation-timing logic, per the brief. We do not unit-test `httpx` or FastAPI routes. Integration testing is done by running against `api-canary.heygen.com` and watching it for a few minutes, then for 24 hours.

---

## 12. Build sequence (incremental, not interleaved)

Phase 1 — single session, no rotation, no recovery:
1. `config.py`, `logging_setup.py`, `client.py`.
2. `corpus.py`, `pacing.py`.
3. `session.py`, `feeder.py`, `poller.py`.
4. Minimal `supervisor.py` that opens one session and runs the feeder.
5. `http_server.py` + `wrapper.html`.
6. End-to-end run against canary: avatar speaks the placeholder corpus for ~5 minutes, OBS picks up the HLS via the wrapper page.

Phase 2 — rotation:
7. `rotator.py`.
8. Supervisor learns to spawn the rotator at `T = max - rotation_lead`.
9. Manual test: set `max_session_time_sec` to ~120s (config override) and watch two rotations happen.

Phase 3 — recovery:
10. Wire `_on_session_death` into the poller + feeder error paths.
11. Manual test: while a session is healthy, `curl -X POST` the `/text` endpoint with `final:true` from a separate shell. Orchestrator should detect death and recover within ~15s.

Phase 4 — 24h soak:
12. Run for 24h against canary. Audit logs. Confirm done-criteria.

No interleaving. Each phase ends with a manual verification before the next starts.

---

## 13. Out of scope (explicit)

- LLM-driven script production (Module 2).
- Activity-screen browser viewport, word-timestamp sync (Module 3).
- Cross-fade audio at rotation boundary (v2 polish — 1–2s cut accepted now).
- obs-websocket integration (v2 polish — page-level hot-swap is enough).
- Reading or referencing any code under `ai-twitch-streamer/`.
- Process-level supervision (systemd / etc. — deploy concern, not orchestrator concern).
- Anything related to the per-word SSE endpoint at `/words` — Module 3's job.
- The placeholder corpus is committed in Module 1 because it doubles as the production safety fallback: when Module 2 crashes or stalls, the orchestrator falls back to placeholder feeding so the stream never goes dark. Placeholder content must therefore remain safe-by-construction (no proper nouns, no URLs, no opinions a snarky persona might disown later). The current corpus is a single minimal neutral beat — the producer is expected to take over within seconds, and a long corpus would just play unrelated content during that bridge.

## 14. Forward-compatibility hook — `inject_priority_text`

The session interface exposes two text-push methods, designed in now even though only one is used in Module 1:

```python
class Session:
    async def append_text(self, delta: str, final: bool = False) -> int:
        """Normal/placeholder text push. Used by PlaceholderFeeder and by
        Module 2's main script delivery path. Returns server `buffered_bytes`."""
        ...

    async def inject_priority_text(self, delta: str) -> int:
        """Out-of-band push channel for Module 2 acknowledgment lines —
        'just got one from {username}, slotting in', etc. In Module 1 this
        is an alias for `append_text(delta, final=False)`; Module 2 may later
        evolve it to interleave priority text ahead of queued placeholder
        content. The architectural slot is what matters now — retrofitting a
        second push channel onto a single-stream design after Phase 4 would
        require restructuring the feeder loop."""
        return await self.append_text(delta, final=False)
```

Reasoning: the API has exactly one text-append endpoint per session, so "priority" cannot mean a different transport — it can only mean producer-side scheduling. Phase 1 has nothing to schedule against (only the placeholder feeder runs), so the two methods collapse to the same call. The split exists purely so Module 2 calls `inject_priority_text` from day one and the producer-side scheduling logic can be added later without touching Module 2.

---

## 15. Open questions for user signoff

Before I start Phase 1, please confirm:

1. **This whole document.** Any structural changes you want before I touch code?
2. **Pacing bands** — TARGET_LOW=30s, TARGET_HIGH=45s, WARMUP_CAP=60s. OK to ship these as defaults in `config.toml`?
3. **Rotation lead** — 30s before max_session_time. OK?
4. **Polling interval for `/current_hls`** — 1s. OK? (Higher = cheaper, lower = faster swap.)
5. **wrapper.html cdn.jsdelivr.net for hls.js** — OK to fetch from CDN? Alternative is bundling hls.js into the repo (~150KB) for fully-offline operation. CDN is simpler; bundling is one-fewer external dependency.
6. **Placeholder corpus** — I'll commit ~50 paragraphs of public-domain philosophy (Marcus Aurelius / Epictetus translations) as the starter set. OK with the genre, or do you have a corpus you'd rather use?
7. **uvicorn host** — `127.0.0.1:8765`. If OBS runs on a different machine, this needs to be `0.0.0.0`. Assuming OBS is on the same Linux box; correct me if not.

Once signed off, I'll begin Phase 1.
