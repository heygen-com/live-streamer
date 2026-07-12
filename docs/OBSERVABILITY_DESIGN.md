# Observability Redesign — "every session traceable by one key"

> Written 2026-07-11 after a full instrumentation audit of the running code (branch `dev`),
> a 30-day Datadog/Temporal trace of all sessions, and a survey of 2025-26 best practice.
> Goal: an AI agent (or human) can answer **"what happened to session X and why"** in
> one SQL query instead of hours of cross-referencing four log files in three timezones.

---

## 1. What we learned from the audit (the ground truth)

### 1.1 Data we ALREADY collect (and its retention)

| Store | Retention | Quality |
|---|---|---|
| `heygen-stream-m1.stdout.log` (183 MB) | full history since Jun 4 | ✅ structured `key=value`, UTC — the best local record |
| `heygen-stream-showrunner.stderr.log` (998 MB) | full history | ⚠️ free-text, **local time, date-less** (`%H:%M:%S`) |
| `state/event_log*.sqlite` (showrunner) | ❌ **~18 h** (pruned to last 20 archives) | ✅ richest structured timeline (segments, cues, browser actions, errors) |
| `logs/live-run-archived-*` (llm_responses.jsonl, show_conversation.jsonl) | ❌ last 20 (~18 h) | ✅ raw LLM + spoken-word forensics |
| M1 `sessions` SQLite (persistence.py) | full | ✅ one row/session but thin (no pushes/cues/frames/cause taxonomy) |
| `state/verdicts.sqlite` | full since Jun 5 | ✅ 11k+ rows — but `session_id` column **NULL in every row** |
| Marker-timing JSONL | `/tmp` (lost on reboot) | ⚠️ the cue-alignment forensic trail |
| Datadog (HeyGen backend) | 30 d flex / 7 d hot | ✅ but **only joinable by `stream_id`**, which local stores don't carry |

**Conclusion: the problem was never data volume. It was (a) no shared join key across
components, (b) the richest data being deleted after 18 hours, (c) three timestamp regimes.**

### 1.2 Join keys that exist today

- `stream_id` (= HeyGen session id = **Temporal `AvatarRealtimeWorkflow` workflow_id** =
  the Datadog join key). M1 logs it (`supervisor.heygen_realtime_workflow_id`,
  supervisor.py:513) — **but it never reaches the showrunner event_log, verdicts, cue
  lifecycle lines, or OBS heartbeat records.**
- `segment_id` — showrunner-minted per push; present on both sides
  (`autonomous_loop.scene_pushed` ↔ `producer.push_segment_ok`). The one working bridge.
- `episode_id`, `show_id`, `twitch_msg_id`, `client_id` (player) — all siloed.

### 1.3 The gaps that made incidents take hours (from the instrumentation map)

1. No per-session summary joining pushes + cues + episodes + end cause.
2. Planned rotation vs crash vs zombie vs starvation-forced rotation are **indistinguishable** in logs.
3. Player-clock history not persisted (only instantaneous `/debug/state`; freeze forensics impossible after the fact).
4. Wall-vs-media drift computed only by an offline tool, never live.
5. HeyGen API append/cancel latency never logged.
6. OBS state (output, 3 frame-loss counters, congestion) alert-only — no time series.
7. `/debug/state` ring buffers (25 pushes / 100 events) lost every 50-min rotation.
8. LLM `request_id`/latency in-memory only; not in the durable jsonl.
9. Showrunner timestamps: local time, no date, free-text.

### 1.4 What the 30-day backend trace proved we must be able to see

- **Zombie sessions**: HeyGen reported `state=READY`/`status=streaming` at 30-100× normal
  rate while rendering ~0 frames (Jul 4-8, bad GPU node `gmi-az-2-worker-15`).
  → local layer must track *evidence of rendering* (player clock advance), not API status.
- **Credit exhaustion**: 38 h fully dark (Jul 8-9), 3,659 consecutive 402s, **no alert fired**
  (HeyGen's monitor keys on 5xx). → local layer must alert on 402 + low balance itself.
- **Churn**: Jul 2 had 167 sessions averaging 7.6 min (healthy: ~29 × 48 min). → per-session
  summary + rotation-cause taxonomy makes churn visible in one GROUP BY.

---

## 2. Design principles (2025-26 consensus, adapted)

1. **Wide events / canonical log lines** (Stripe-style): one rich summary row per unit of
   work. Units here: *session* (~30/day), *segment/push*, *cue*, *minute*.
2. **SQLite (WAL) as the single local system of record.** All processes write; UTC epoch
   only. "AI SRE = LLM + SQL over full-fidelity telemetry" — the agent queries `sqlite3`
   directly. No OTel SDK, no collector daemon, no k8s. (Refs: Stripe canonical log lines;
   Morrell "practitioner's guide to wide events"; ClickHouse AI-SRE architecture.)
3. **Correlation IDs, not span trees.** Two-level key: `session_id` on *everything* +
   `segment_id` for the text→TTS→cue→audio pipeline. OTel `session.id` naming convention
   (with `session.previous_id` chaining rotations) without the SDK.
4. **Local data stays local; join to Datadog/Temporal at query time** by
   `stream_id`/`workflow_id` via the Datadog MCP. Optionally push milestone events only.
5. **Flight-recorder for high-frequency signals**: sample player clock / OBS stats at
   5-10 s into a ring table; keep 48 h raw, roll up to minutes forever.

---

## 3. Target architecture

```
                       ┌──────────────────────────────────────────────┐
                       │  state/observability.sqlite  (WAL, UTC-only) │
                       │                                              │
 M1 (obslog lib) ─────▶│  events            (needle-finding)          │
 showrunner (obslog) ─▶│  session_summary   (1 wide row / session) ◀──┼── "what happened to X?"
 chat_ingester ───────▶│  segments          (1 row / push, both-side) │
 obs_heartbeat ───────▶│  samples           (5-10s: clock, OBS, sys)  │
 wrapper.html beacons ▶│  minute_health     (1 row / minute = SLO)    │
 rotator/restart-stack▶│  restarts          (cause-tagged)            │
                       │  _meta             (schema + enum docs)      │
                       └──────────────────────────────────────────────┘
                                   ▲                        │
                     sqlite3 (Claude, canned queries)       │ session_summary.workflow_id
                                   │                        ▼
                              SCHEMA.md          Datadog / Temporal (via MCP, query-time join)
```

### 3.1 Schema (v1)

```sql
-- every structured event from every component
CREATE TABLE events (
  ts_utc      REAL NOT NULL,          -- unix epoch, seconds (fractional)
  session_id  TEXT,                   -- HeyGen stream_id; NULL only pre-session
  segment_id  TEXT,
  component   TEXT NOT NULL,          -- m1|showrunner|chat|obs_hb|wrapper|rotator|slo
  event_type  TEXT NOT NULL,          -- namespaced, e.g. supervisor.session_end
  severity    TEXT NOT NULL DEFAULT 'info',
  attrs       TEXT NOT NULL DEFAULT '{}'   -- JSON
);
CREATE INDEX ev_session ON events(session_id, ts_utc);
CREATE INDEX ev_type    ON events(event_type, ts_utc);
CREATE INDEX ev_ts      ON events(ts_utc);

-- THE wide event: finalized at teardown, emitted even on crash paths
CREATE TABLE session_summary (
  session_id        TEXT PRIMARY KEY,      -- = HeyGen stream_id = Temporal workflow_id
  previous_session  TEXT,                  -- rotation chain (OTel session.previous_id)
  workflow_id       TEXT,                  -- same value, kept explicit for the DD join
  started_utc       REAL, ended_utc REAL, lifetime_sec REAL,
  end_cause         TEXT,   -- planned_rotation|starvation_rotate|zombie_rotate|remote_gone|
                            -- hls_provision_timeout|credit_402|operator|crash|unknown
  end_detail        TEXT,
  -- pipeline counters
  segments_pushed INTEGER, segments_rejected INTEGER, appends INTEGER,
  bytes_pushed INTEGER, speech_sec REAL,
  cues_fired INTEGER, cues_failed INTEGER, cue_lag_p50_ms REAL, cue_lag_p95_ms REAL,
  -- playback truth (evidence of rendering — defeats zombie 'status=streaming')
  clock_advance_ratio REAL,   -- Δmedia/Δwall over session; ~1.0 healthy
  stall_count INTEGER, stall_sec_total REAL, max_stall_sec REAL,
  words_sse_stale_sec REAL, fuse_activations INTEGER,
  -- API health
  create_latency_ms REAL, append_latency_p95_ms REAL,
  api_402_count INTEGER, api_5xx_count INTEGER,
  -- context
  episode_ids TEXT, repos_roasted TEXT,        -- JSON arrays
  obs_output_active_pct REAL, obs_frames_dropped INTEGER,
  showrunner_show_id TEXT,
  notes TEXT
);

-- both-sides record of every push (join of scene_pushed + push_segment_ok/409)
CREATE TABLE segments (
  segment_id TEXT PRIMARY KEY, session_id TEXT,
  planned_utc REAL, pushed_utc REAL, accepted INTEGER, reject_reason TEXT,
  script_chars INTEGER, est_speech_sec REAL, marker_count INTEGER,
  runway_before REAL, runway_after REAL, clock_source TEXT,
  first_word_utc REAL, last_word_utc REAL,      -- from words SSE
  cue_count INTEGER, cue_failures INTEGER, cue_lag_p95_ms REAL,
  episode_id TEXT, repo TEXT, heygen_append_latency_ms REAL
);

-- flight recorder (48h raw, then pruned; minute rollups live forever in minute_health)
CREATE TABLE samples (
  ts_utc REAL NOT NULL, session_id TEXT, kind TEXT NOT NULL,
  -- kind='player': current_time_sec, anchor_age_ms, buffer_ahead_sec, advance_ratio
  -- kind='obs'   : output_active, render_skipped, encode_skipped, net_dropped, congestion, fps
  -- kind='sys'   : cpu, mem_pressure, disk_free_gb
  -- kind='runway': runway_sec, clock_source, queue_depth
  attrs TEXT NOT NULL
);
CREATE INDEX smp ON samples(kind, ts_utc);

-- the SLO ledger: 1 row/minute, materialized by the slo daemon
CREATE TABLE minute_health (
  minute_utc INTEGER PRIMARY KEY,       -- floor(epoch/60)
  session_id TEXT,
  live INTEGER, speaking INTEGER, clock_advancing INTEGER,
  obs_streaming INTEGER, twitch_live INTEGER,
  good INTEGER,                          -- the SLI bit
  fault TEXT                             -- component blamed when bad: heygen_gpu|credits|obs|m1|showrunner|network|unknown
);

-- cause-tagged restarts (kills the "rotation vs crash" ambiguity)
CREATE TABLE restarts (
  ts_utc REAL, component TEXT, cause TEXT,  -- planned_rotation|launchd_crash|operator|watchdog
  detail TEXT
);

CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT);  -- schema_version, event_type docs
```

### 3.2 The key mechanism changes (per component)

**Shared writer lib — `common/obslog.py`** (~100 lines): `emit(event_type, severity, attrs,
session_id=None, segment_id=None)`; opens the DB WAL with `busy_timeout=5000`; stamps UTC
epoch; also mirrors to the existing Python logger so human-readable logs keep working.
All five processes import it. (At tens of events/sec WAL handles multi-process writes fine.)

**M1**
- On `session_ready`: INSERT the `session_summary` skeleton (session_id, previous_session,
  workflow_id, started_utc) and broadcast `session_id` on the existing `/control/sessions`
  SSE (already carries it) — showrunner subscribes and stamps it on everything thereafter.
- Wrap HeyGen client calls (`create/append/cancel`) with latency capture → `events` +
  rolling percentiles into the summary.
- On teardown (ALL paths, incl. crash handler): finalize the wide row — the Stripe rule:
  *emit the canonical line even when the request dies.*
- `/producer/push_segment`: upsert `segments` row (accepted + 409s both).
- New `POST /beacon` for wrapper.html (below).

**wrapper.html** (we own it): every 5 s POST a beacon — monotonic heartbeat counter,
`currentTime`, buffered-ahead sec, advance-ratio since last beacon, hls.js error events
(`BUFFER_STALLED_ERROR` etc.), `client_id`, `session_id`. Missed heartbeats = CEF wedged
(the only reliable CEF-freeze signal that exists). M1 persists to `samples` and
counts stalls into the summary.

**showrunner**
- Fix logging: UTC, full date, key=value (reuse M1's `StructuredFormatter`). One-line change
  in `run_autonomous_loop.py:802`.
- Subscribe to session-change SSE; stamp `session_id` on every event_log row, every
  cue_lifecycle, every verdict INSERT (the column already exists!), the marker log.
- Stop pruning `event_log` to 20 archives → retain 30 days (≈ a few hundred MB, trivial;
  disk_watchdog already budgets state/ at 1 GB — raise to 3 GB).
- Move marker JSONL off `/tmp` into `logs/live-run/`.
- Write `segments.planned_utc/cue_*` fields; include LLM `request_id`+latency in
  `llm_responses.jsonl`.

**obs_heartbeat** → rename concept to *station watchdog*: every 10 s persist an `obs`
sample (GetStats + GetStreamStatus: the 3 frame-loss counters separately, congestion,
output_active) instead of alert-only; poll Twitch Get Stream every 60 s → `twitch` sample.
Freeze recovery: **rotate the M1 session (new session_id = clean clock) instead of
reloading the browser source** (fixes the §6.5 cue-desync side effect; closes HANDOFF §10.2).

**rotator / restart-stack.sh**: before killing, INSERT into `restarts(cause='planned_rotation')`
and touch `state/planned_restart.flag`; M1's next boot reads+clears the flag → session_summary
`end_cause='planned_rotation'`. launchd respawn with no flag = `crash`. Starvation/zombie
watchdogs tag their own causes. **This single change makes churn-vs-rotation analyzable.**

**New tiny daemon — `slo_writer`** (launchd, 60 s): computes `minute_health` from the last
minute of samples/events; evaluates burn rates (Google SRE multi-window: page at 14.4×
over 1 h∧5 m; ticket at 1× over 3 d); sends Discord via existing `notify.py`. Also owns the
**credit sentinel**: any 402 event or balance-below-threshold → immediate alert (closes the
38-hour blind spot). SLOs: availability 99.5%/30 d (budget ≈ 3.6 h), quality 99%/30 d.

### 3.3 Zombie auto-rotate (uses the new data)

Detector (in M1, replacing trust in `status=streaming`): if `status=streaming` AND
clock_advance_ratio < 0.1 over 60 s AND wrapper heartbeat alive (so it's not OBS/CEF) →
`end_cause='zombie_rotate'`, rotate. Backoff: if the last 3 sessions each died < 10 min,
double the recreate delay up to 10 min (stops the Jul-2-style 167-session churn that
burned the credits) and alert.

### 3.4 The Datadog/Temporal join, formalized

`session_summary.workflow_id` **is** the Temporal workflow id and the Datadog key —
worker logs, `workflow-scheduler` start/complete, api_service session calls are all
scoped by it. Incident runbook becomes:

```sql
SELECT * FROM session_summary WHERE session_id='X';          -- local wide row
SELECT * FROM events WHERE session_id='X' ORDER BY ts_utc;   -- local narrative
```
→ then one Datadog MCP query filtered by that workflow_id for the backend half.
Ask HeyGen infra to add the session id as a Temporal **custom Search Attribute** on
`AvatarRealtimeWorkflow` to make the Temporal-side lookup first-class.

### 3.5 Agent interface

- `docs/SCHEMA.md` + `_meta` table: every event_type, enum, and "what normal looks like".
- `scripts/oq` (one-shot query helper): `oq session <id>`, `oq last-bad-minutes 24h`,
  `oq why-rotated <id>` — thin wrappers over canned SQL, also usable by humans.
- HANDOFF §6 failure catalog updated to reference `end_cause`/`fault` enums — the
  runbook-to-data bridge.

---

## 4. Rollout plan

| Phase | Effort | Contents |
|---|---|---|
| **0 — tonight, zero risk** | ~1 h | showrunner UTC+date structured logging; stop event_log pruning at 20 (keep 30 d); marker log off /tmp; populate `verdicts.session_id`; restart-cause flag file |
| **1 — the DB + lib** | ~½ day | `observability.sqlite` schema, `obslog.py`, M1 session_summary skeleton+finalize, segments table, session-id broadcast → showrunner stamping |
| **2 — playback truth** | ~½ day | wrapper.html beacons, obs_heartbeat→station-watchdog sampling, HeyGen API latency wrap |
| **3 — judgment layer** | ~½ day | slo_writer + minute_health + burn-rate/credit alerts; zombie auto-rotate + churn backoff |
| **4 — interfaces** | ~½ day | SCHEMA.md, `oq`, HANDOFF update, dashboard export job |

Backfill: a one-off parser can rebuild approximate `session_summary` rows for Jun 4→now
from the 183 MB M1 log (it has session_ready/session_end/audit lines for every session).

## 5. What we deliberately do NOT do

- No OTel SDK/collector, no Prometheus, no Grafana — a daemonless SQLite + cron fits a
  single Mac mini and an AI analyst better, and adds zero new failure modes to a box that
  already wedges.
- No bulk log shipping to Datadog (cost, retention cliff, wrong org); milestone events only.
- No same-session player reloads as "recovery" (proven to cause cue desync) — rotation is
  the only clean recovery, now cause-tagged.
