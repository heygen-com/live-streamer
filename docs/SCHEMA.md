# state/observability.sqlite — schema & query guide

> The single local system of record for "what happened to session X and why"
> (design: `docs/OBSERVABILITY_DESIGN.md`). WAL mode; **all timestamps are UTC
> unix epoch seconds** (`REAL`) except `minute_health.minute_utc`
> (`floor(epoch/60)`, INTEGER). Written by: M1 (obslog.py — sessions, segments,
> events, player samples), `scripts/station_sampler.py` (obs/twitch samples),
> `scripts/slo_writer.py` (minute_health). Read it with `sqlite3` or
> `scripts/oq` (canned queries).

**The one join key:** `session_id` = HeyGen stream_id = the id in
`/v3/avatar-realtime/<id>/...` = the **Temporal `AvatarRealtimeWorkflow`
workflow_id** = the Datadog scoping key. Same value in the showrunner's
`state/event_log*.sqlite` (`event_log.session_id`) and
`state/verdicts.sqlite` (`repo_scores.session_id`, `roasted_repos.session_id`).

## Tables

### session_summary — ONE wide row per HeyGen session (read this first)
| column | meaning |
|---|---|
| `session_id` PK | the join key (above) |
| `previous_session` | rotation chain (OTel `session.previous_id` semantics) |
| `workflow_id` | same value, kept explicit for the Datadog/Temporal join |
| `started_utc / ended_utc / lifetime_sec` | session bounds. `ended_utc` NULL = live right now (or a row awaiting crash-finalize) |
| `end_cause` | **the taxonomy** — see enums below |
| `end_detail` | the raw end_reason string end_cause was derived from |
| `rotation_index` | M1's in-process session counter (resets each M1 boot) |
| `segments_pushed / segments_rejected` | push counts (from the segments hooks) |
| `appends / bytes_pushed / speech_sec / last_status` | session counters at teardown |

A row is inserted at `session_ready` and finalized at teardown **on every
path** — if the process died hard, the next M1 boot finalizes the orphan with
`end_cause` from the restart flag (`planned_rotation`) or `crash`.

### segments — one row per showrunner push, accepted AND rejected
`segment_id` PK, `session_id`, `pushed_utc`, `accepted` (0/1), `reject_reason`
(`session_remote_gone | player_clock_not_ready |
runway_above_direct_push_threshold | append_failed: ...`), `script_chars`,
`marker_count`, `runway_before/after`, `clock_source`
(`player_backlog | producer_estimate | producer_estimate_fuse`),
`buffered_bytes`, `append_latency_ms` (the HeyGen append round trip).

### events — the narrative, keyed by session/segment
`ts_utc, session_id, segment_id, component (m1|showrunner|obs_hb|wrapper|slo),
event_type, severity (info|warning|error), attrs (JSON)`.
Event types written today: `session.started`, `session.ended`,
`player.stall_started`, `player.stall_ended`, `zombie.rotate_triggered`,
`wrapper.*` (in-page player diagnostics, forwarded via /debug/showrunner_event).

### samples — the flight recorder (raw kept ~48 h, pruned hourly by M1)
`ts_utc, session_id, kind, attrs (JSON)`:
- `kind='player'` (M1, ~10 s): `ct` (media currentTime), `age_ms` (anchor age),
  `clock_ready`, `runway_sec`, `clock_source`, `queue_depth`, `status`.
- `kind='obs'` (station_sampler, ~10 s): `reachable`, `output_active`,
  `reconnecting`, `congestion`, `fps`, `avg_render_ms`, `cpu`, `output_bytes`,
  and per-interval deltas `d_render_skipped / d_encode_skipped / d_net_dropped`
  (+ `_total` mates) — the three OBS loss types have different root causes:
  render = compositing overload, encode = encoder overload, net = uplink.
- `kind='twitch'` (station_sampler, ~60 s, only with TWITCH_CLIENT_ID +
  TWITCH_APP_ACCESS_TOKEN): `live`, `viewers`.

### minute_health — the SLO ledger (written by slo_writer, kept forever)
`minute_utc` PK, `session_id`, `live`, `speaking`, `clock_advancing`,
`obs_streaming`, `twitch_live` (NULL = source unavailable that minute),
`good` (the SLI bit), `fault` (see enums). SLO: 99.5%/30 d availability
(budget ≈ 3.6 h/month); alerts: page >14.4× burn (1 h ∧ 5 m), ticket 1× / 3 d.

### restarts — cause-tagged process restarts
`ts_utc, component, cause (planned_rotation | crash | operator | watchdog), detail`.

## Enums (the shared vocabulary — HANDOFF §6 maps to these)

**`session_summary.end_cause`** — `planned_rotation` (the ~50-min rotator; normal),
`zombie_rotate` (status=streaming but frozen clock while appends landed → auto-rotated;
HANDOFF §6.2c), `starvation_rotate`, `remote_gone` (HeyGen 404'd it, §6.2),
`hls_provision_timeout` (never got HLS — GPU pool not picking up, §6.2a),
`credit_402` (§6.3), `idle_timeout`, `operator`, `crash`, `unknown`.

**`minute_health.fault`** — `credits` (402 sentinel hot), `m1` (healthz
unreachable), `obs` (OBS reachable-but-not-streaming or down),
`heygen` (no streaming session), `heygen_gpu` (streaming but clock frozen —
the zombie signature), `unknown`.

## What normal looks like
- ~29 sessions/day, `end_cause='planned_rotation'`, lifetime ≈ 2900 s.
- `segments`: accepted ≫ rejected; `clock_source='player_backlog'` dominant;
  `append_latency_ms` low hundreds. Fuse (`producer_estimate_fuse`) in short
  bursts only.
- `player` samples: `ct` advancing ≈ wall rate, `age_ms` < 1000.
- `obs`: `output_active=1`, deltas ≈ 0, congestion ≈ 0.
- `minute_health`: `good=1` ≥ 99.5% of minutes.

## Canned queries (`scripts/oq` wraps these)
```sql
-- the wide answer for one session
SELECT * FROM session_summary WHERE session_id LIKE 'PREFIX%';
-- its narrative
SELECT datetime(ts_utc,'unixepoch'), event_type, severity, attrs
  FROM events WHERE session_id LIKE 'PREFIX%' ORDER BY ts_utc;
-- churn / cause mix by day
SELECT date(started_utc,'unixepoch') d, end_cause, COUNT(*), ROUND(AVG(lifetime_sec)/60,1) avg_min
  FROM session_summary GROUP BY d, end_cause ORDER BY d DESC;
-- bad minutes + blame, last 24h
SELECT datetime(minute_utc*60,'unixepoch') t, fault FROM minute_health
  WHERE good=0 AND minute_utc > strftime('%s','now')/60 - 1440 ORDER BY t;
-- availability, last 7d
SELECT ROUND(100.0*AVG(good),3)||'%' FROM minute_health
  WHERE minute_utc > strftime('%s','now')/60 - 7*1440;
```
Then take `session_id` to Datadog (MCP) — it scopes `workflow-scheduler`,
`api_service`, and the GPU-worker logs directly. **Datadog gotcha:** queries
older than ~7 days need `storage_tier: flex_and_indexes` or they return
misleading zeros (HANDOFF §8).
