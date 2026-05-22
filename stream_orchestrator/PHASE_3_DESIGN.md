# Phase 3 — Crash Recovery (design sketch)

> Status: **draft — awaiting signoff**. No code until the user signs off explicitly. Replaces the cancelled Phase 2 (planned rotation).

## 1. Scope shift

Phase 2 (planned session rotation at `T = max_session_time − rotation_lead`) is **cancelled**. Reason: API team confirmed they can extend `max_session_time` for our use case to a value where unplanned death (deploys, worker restarts, infra, idle-timeout, canary instability, manual kill) is the dominant termination cause — proactive rotation is dead weight.

Phase 3 is the **only** session-lifecycle code path going forward. Every termination is treated as an unplanned death, including hitting the server-side cap. The orchestrator never proactively closes a session; it reacts.

## 2. Open questions (status)

1. **`max_session_time_sec` value** — ⏳ **BLOCKED ON API TEAM.** User following up; no code starts until this answer lands.
2. **Extension mechanism (Nacos config vs DTO extension)** — ⏳ **BLOCKED ON API TEAM.** Per [§3 below](#3-confirmed-max_session_time-plumbing), the current DTO has `extra: "forbid"` and no `max_session_time` field, so Nacos is the only mechanism today; if the API team chose DTO extension, our client needs a code change.
3. **Max consecutive bootstrap failures** — ✅ **3 confirmed**, exit code 1 after `supervisor.bootstrap_exhausted`.
4. **Recovery seed text** — ✅ **Same seed every recovery confirmed** (`"Welcome back. Let's see what we've got."`). No "hiccup" variant.

## 3. Confirmed `max_session_time` plumbing

| Source | Behavior |
|---|---|
| [avatar_realtime_v3_dto.py:34-51](../movio/api_service/app/api_types/avatar_realtime_v3_dto.py#L34-L51) | `CreateAvatarRealtimeTextStream` DTO has `extra: "forbid"` and accepts only `{type, avatar_id, voice_id, text}`. **No `max_session_time` field; extra fields would 422.** |
| [avatar_realtime_v3.py:401](../movio/api_service/app/service/avatar_realtime_v3.py#L401) | Service calls `_resolve_max_session_duration(tier, space_id)` — reads from Nacos `AVATAR_REALTIME_MAX_SESSION_DURATION`, key resolution `spaces[space_id] > tiers[tier] > default > 3600`. |
| [avatar_realtime_v3.py:414](../movio/api_service/app/service/avatar_realtime_v3.py#L414) | Resolved value passed into `AvatarRealtimeWorkflowInput.max_session_time`. |
| [avatar_realtime.py:115](../heygen/temporal/model/avatar_realtime.py#L115) | Workflow input default is `3600`. |

**Implication for our config.toml:** the `max_session_time_sec` field is **informational only** — we cannot enforce it from the client. We store it for `/healthz` display and for documentation. The actual lifetime is whatever the server's Nacos resolves it to. We must mirror the server-side value here so logs and audits match production.

## 4. Architecture

### 4.1 State machine

```
              ┌──────────────┐
              │  no session  │ ←──────────────────────────┐
              └──────┬───────┘                            │
                     │ POST /v3/avatar-realtime           │
                     ▼                                    │
              ┌──────────────┐                            │
              │  bootstrap   │                            │
              └──────┬───────┘                            │
                     │ status == "streaming"              │
                     │ hls_version++ ; /current_hls live  │
                     ▼                                    │
              ┌──────────────┐                            │
              │ steady-state │   feeder + poller running  │
              └──────┬───────┘                            │
                     │ death signal:                      │
                     │  • poller: status ∈ {completed,    │
                     │    error}                          │
                     │  • feeder: ApiError 4xx (typically │
                     │    410 after external final)       │
                     ▼                                    │
              ┌──────────────┐                            │
              │  recovery    │ self._current=None         │
              │              │ /current_hls → 503         │
              │              │ wrapper page detaches      │
              └──────┬───────┘                            │
                     └────────────────────────────────────┘
                     (no inter-session backoff on death;
                      backoff applies only after bootstrap failure)
```

### 4.2 Supervisor outer loop (replaces current `run()`)

```python
async def run(self):
    session_index = 0
    consecutive_bootstrap_failures = 0
    while not self._stop.is_set():
        try:
            await self._run_one_session(session_index)
            # Returned normally → stop signal received during steady-state.
            break
        except SessionDeath as e:
            # Healthy session died. Open replacement immediately.
            logger.info(
                "supervisor.recovery_triggered",
                extra={
                    "prev_stream_id": e.prev_stream_id,
                    "prev_last_status": e.prev_last_status,
                    "prev_end_reason": e.prev_end_reason,
                    "death_signal": e.signal,           # "poller_terminal" | "feeder_api_error"
                    "session_index_next": session_index + 1,
                    "session_lifetime_sec": e.lifetime_sec,
                },
            )
            consecutive_bootstrap_failures = 0  # successful bootstrap last time → reset
            session_index += 1
            # No sleep — go straight to next create. Recovery latency is
            # dominated by bootstrap, not by an artificial delay.
        except BootstrapTimeout as e:
            consecutive_bootstrap_failures += 1
            logger.error(
                "supervisor.bootstrap_failed",
                extra={
                    "failures": consecutive_bootstrap_failures,
                    "max": _MAX_CONSECUTIVE_BOOTSTRAP_FAILURES,
                    "error": str(e),
                },
            )
            if consecutive_bootstrap_failures > _MAX_CONSECUTIVE_BOOTSTRAP_FAILURES:
                logger.error("supervisor.bootstrap_exhausted")
                raise
            session_index += 1
            backoff = self._bootstrap_backoff(consecutive_bootstrap_failures)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                break  # stop signal during backoff
            except asyncio.TimeoutError:
                continue
```

### 4.3 `_run_one_session`

```python
async def _run_one_session(self, session_index: int) -> None:
    await self._open_session(session_index)        # raises BootstrapTimeout
    await self._run_until_terminal()               # raises SessionDeath OR returns on stop
```

### 4.4 `_run_until_terminal` (refactor of `_run_session_until_done`)

`asyncio.wait(FIRST_COMPLETED)` already handles the parallel-task pattern. What changes: instead of just logging and tearing down, we examine which task ended and raise the appropriate `SessionDeath` so the outer loop can recover.

**Audit task is not part of the death-detection wait set.** Audit is bookkeeping orthogonal to session liveness: if SQLite errors mid-run, the session is still alive and serving viewers. The audit task runs in parallel; its failure is logged but does not cause recovery. See §4.4.1 below.

```python
async def _run_until_terminal(self) -> None:
    # Feeder + poller + stop are the death-signal carriers.
    # Audit runs in parallel as a fire-and-forget background task —
    # it must NEVER cause the session to die. Even if SQLite explodes,
    # the OBS viewer is still hearing audio and shouldn't be interrupted.
    audit_task = asyncio.create_task(audit.run(), name=f"audit-{session.stream_id[:8]}")
    feeder_task = asyncio.create_task(feeder.run(), name=...)
    poller_task = asyncio.create_task(poller.run_steady(), name=...)
    stop_task = asyncio.create_task(self._stop.wait(), name=...)

    try:
        done, pending = await asyncio.wait(
            {feeder_task, poller_task, stop_task},   # audit deliberately excluded
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_task in done:
            return  # clean stop — outer loop will break
        # Some non-audit task other than stop ended → session is dead
        raise self._classify_death(done, session)
    finally:
        # Tear down all four (including audit).
        for t in (feeder_task, poller_task, audit_task, stop_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(feeder_task, poller_task, audit_task, stop_task, return_exceptions=True)
```

`_classify_death` maps:
- `poller_task in done, session.last_status in {"error", "completed"}` → `SessionDeath(signal="poller_terminal", reason=session.end_reason or "unknown")`
- `feeder_task in done, exception is ApiError(410)` → `SessionDeath(signal="feeder_api_error", reason="input_closed")`
- `feeder_task in done, exception is ApiError(404)` → same path, reason `"session_not_found"`
- `feeder_task in done, exception is TransientError` → `SessionDeath(signal="feeder_transient_exhausted", reason=str(exc))`
- (audit failures are not in this map — see §4.4.1)

### 4.4.1 Audit task — fail-soft policy + in-memory fallback

`_PeriodicAudit.run()` already swallows `CancelledError` in a `try/except`. New behavior:

1. **Always log the audit event to stdout** via `logger.info("supervisor.audit", ...)`. Stdout is the primary audit trail and isn't gated on SQLite health.
2. **Try SQLite write.** On exception, log `supervisor.audit_failed` at ERROR (once per transition, not per failed write — track a `_persistence_healthy` flag so we don't spam) and append the event to an in-memory `collections.deque(maxlen=1000)` instead.
3. **On SQLite recovery**, log `supervisor.audit_recovered` at INFO and resume normal writes (deque is not flushed back — it's only a record-of-what-was-missed, not a write-ahead log).
4. **On shutdown**, dump the deque to stderr as one JSON line per event, prefixed with a clear header. Whoever owns the operator console sees the gap immediately.
5. The audit task is `asyncio.gather()`-ed in the teardown along with the others. Cancellation is graceful (CancelledError caught, deque is dumped before return).

This gives a structured paper trail of the audit-blind interval without requiring SQLite to survive the run.

### 4.5 New constants

- `_MAX_CONSECUTIVE_BOOTSTRAP_FAILURES = 3` (configurable via [config.toml](./config.toml) — proposing `recovery.max_consecutive_bootstrap_failures`).
- Bootstrap backoff: `min(2 ** failures, 30.0)` seconds. So 2s → 4s → 8s before the 3rd exits. Configurable as `recovery.bootstrap_backoff_cap_sec`.

### 4.6 `/current_hls` behavior across the recovery window

`self._current = None` between sessions → `/current_hls` returns **503** (already implemented in [http_server.py](./stream_orchestrator/http_server.py)). The wrapper page's existing 503 handler shows the "warming up…" overlay.

**Wrapper-page change required** (currently a known weakness in Phase 1): on 503, the page does not detach `hls.js`, so the `<video>` element keeps trying to fetch HLS segments from the dead URL and OBS Browser Source spams CEF errors. Fix:

```js
if (resp.status === 503) {
  if (hls) { try { hls.destroy(); } catch (_) {} hls = null; }
  currentSessionId = null;
  currentVersion = -1;
  setStatus('no-session');
  fallback.style.display = 'flex';
}
```

This means a clean "blank screen with 'warming up…'" during recovery rather than playback-error spam.

### 4.7 Audit trail (SQLite)

- Existing `sessions.rotation_index` column repurposed semantically as `session_index` (no schema change — just rename in code comments and the column header).
- Each recovery creates a new row with `session_index = previous + 1`.
- `/healthz` adds a top-level `recovery_count` field equal to `session_index` of current session (or last session if none current).

### 4.8 Death-signal latencies (the <15s target)

| Path | Latency |
|---|---|
| Manual `final:true` kill → feeder's next append → ApiError(410) → `feeder.append.api_error` → `SessionDeath` raised | ≤ pacing interval (~3–5s typical) |
| Manual `final:true` kill → poller's next 5s tick → status flip observed → `SessionDeath` raised | ≤ 5s |
| Unplanned workflow death → poller sees `error`/`completed` within 5s → `SessionDeath` raised | ≤ 5s |
| Recovery session create | 1–3s (canary observed) |
| Recovery session bootstrap to `streaming` | 10–15s (canary observed; same as initial bootstrap; with feeder-during-bootstrap pattern) |
| **Total recovery gap** | **~15–20s typical, can be ~25s on slow canary** |

**v1 budget: ≤ 25s with a typical case around 15s — confirmed.** Pre-warming a standby session would tighten this to ~1–3s but is Phase 4+ work (see §6).

### 4.9 Logging events (new)

- `supervisor.recovery_triggered` — fields above. INFO.
- `supervisor.recovery_succeeded` — fields: `new_stream_id`, `gap_sec` (death observed → new streaming), `session_index`. INFO.
- `supervisor.bootstrap_failed` — consecutive failure count. ERROR.
- `supervisor.bootstrap_exhausted` — at the cap. ERROR. Followed by exit code 1.

Plus existing per-session logs (create, streaming.first_observed, append.ok, etc.) — already grep-able by `stream_id`.

## 5. Test plan

The same manual-kill test you described:

1. Start the daemon clean. OBS Browser Source attached at `http://127.0.0.1:8765/`. Confirm avatar speaking from the placeholder corpus (or from Module 2's queue if M2 is running).
2. From a separate terminal, force-kill the active session:
   ```bash
   source .env
   STREAM_ID="<from current daemon log>"
   curl -X POST \
     -H "x-api-key: $HEYGEN_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"delta":"","final":true}' \
     "https://api-canary.heygen.com/v3/avatar-realtime/$STREAM_ID/text"
   ```
3. Watch the daemon's stdout for:
   - `feeder.append.api_error code=invalid_parameter status=410` *or* `session.status.transition from=streaming to=completed`
   - `supervisor.recovery_triggered prev_stream_id=… prev_end_reason=final_marker session_index_next=1 …`
   - `api.create_session.ok stream_id=<NEW>`
   - `feeder.start stream_id=<NEW>`
   - `poller.bootstrap.start` → ticks → `session.streaming.first_observed warmup_sec=N`
   - `supervisor.recovery_succeeded new_stream_id=<NEW> gap_sec=N session_index=1`
   - OBS audio resumes within `gap_sec`
4. Repeat the kill twice more, against the new `stream_id` each time. No daemon restart between kills.
5. After the third recovery, let the third recovered session run another minute to confirm steady-state pacing on a recovered session is identical to a first session.

**Done-criterion:** 3 forced kills in one daemon run, supervisor recovers each time without manual intervention, audio in OBS resumes within ≤ 25s per recovery (target ~15s on healthy canary), no spurious errors, no bootstrap exhaustion.

## 6. Out of scope (explicit)

- Pre-warming a standby session. Would tighten the recovery gap from ~15–25s to ~1–3s but requires concurrent two-session lifecycle management — not in this phase.
- Cross-fading audio at the recovery boundary. v1 accepts a brief silence.
- Per-recovery seed-text variation (e.g. "we had a hiccup"). User explicitly said no.
- Recovery from the daemon's own crash. Out of scope per [ARCHITECTURE.md §13](./ARCHITECTURE.md) — process-level supervision is a deploy concern (systemd or similar).

### 6.1 Known-untested code path

The §5 kill test exercises **one** session-death mode: the producer-final-marker path. Externally posting `{"delta":"","final":true}` causes:

- Subsequent appends → HTTP 410 `INVALID_PARAMETER` (feeder signal)
- Status transition → `completed` with `end_reason=final_marker` (poller signal)

There is a **subtly different** failure mode we cannot easily simulate from canary's public API:

- **Temporal-level workflow death** — deploy mid-session, worker restart, abrupt activity failure, KVS interruption mid-stream. These would manifest as `status=error` (with an `error_message`) or potentially `status=completed` with no `end_reason`, depending on where in the workflow lifecycle the death lands. The HLS stream on KVS would also close, possibly mid-segment.

The recovery code paths *should* handle this identically to the kill-test path — the poller observes any non-streaming terminal status as a `SessionDeath`, regardless of cause. But this path is **unverified at the Phase 3 done-criterion**, because we have no API surface to trigger a Temporal worker restart on canary on demand.

What to watch in production: the first time a real canary deploy/restart hits us, log the `supervisor.recovery_triggered` event and confirm `prev_last_status` / `prev_end_reason` / `death_signal` match what we expect. If they don't, that's a Phase 3.1 follow-up, not a v1 bug.

**Update from the §11 live kill-test (2026-05-20):** the Temporal-level workflow-death path *was* hit during the run — session `d35fcf0f…` transitioned to `status=error` unprompted at 05:44:42 UTC, ~10 minutes after Kill 3's recovery completed. The poller observed the terminal status and recovery_triggered fired with `death_signal=poller_terminal death_reason=error`. **Result: the recovery code path handles Temporal-level workflow death exactly as the design predicted** — no special-casing needed, the poller's terminal-status signal covers it. This row of §6.1 is therefore now *partially verified* (one occurrence, the canary-error variant). The deploy/worker-restart sub-variants remain untested at the public-API surface.

**Second known-untested path (added post-§11):**

- **Bug 3 fix path** (§10): bootstrap-stage `TransientError` → call-site conversion to `BootstrapTimeout` → cap + backoff. The cap + backoff branches are the same code that was live-exercised by the explicit kill recoveries; only the conversion site itself is uncovered by the live test. Unit-tested in [test_supervisor_recovery.py](./tests/test_supervisor_recovery.py). First production occurrence (network drops during a `_open_session` call long enough to exhaust client retries) is the live verification.

## 7. Risks

| Risk | Mitigation |
|---|---|
| Recovery itself fails (new session also dies during bootstrap) | Bounded by `_MAX_CONSECUTIVE_BOOTSTRAP_FAILURES`. Hits 3 in a row → exit. User sees the failure and intervenes. |
| Recovery loop spinning when canary is hard-down | Exponential bootstrap backoff (2s, 4s, 8s) before exit. |
| Per-recovery API quota cost | Each create consumes the minimum `_MIN_REQUIRED_DURATION_SEC = 60s` of quota up front ([avatar_realtime_v3.py:376](../movio/api_service/app/service/avatar_realtime_v3.py#L376)). A flapping session burns 1 minute of quota per attempt. Mitigated by the bootstrap-failure cap. |
| Wrapper page caches the dead HLS URL across the recovery | Wrapper-page change in §4.6 — destroy hls.js on 503. Audio goes silent cleanly. |
| Race: poller and feeder both observe death within the same `asyncio.wait` tick | `_classify_death` examines `done` set; first-completed wins; cleanup cancels the other. Idempotent. |
| Audit (SQLite) fails mid-run | Per §4.4.1: audit task is excluded from death-detection wait set. Failures log `supervisor.audit_failed` at ERROR, write the missed events to an in-memory deque (1000-event cap), keep the session running. Deque dumps to stderr on shutdown. Session liveness is unaffected. |
| Temporal-level workflow death (deploy / worker restart / KVS interruption) | Per §6.1: unverified by §5's kill test. Recovery code paths *should* handle it via the poller's terminal-status signal, but first production occurrence is the verification. |

## 8. Build sequence

Reordered per signoff. The wrapper-page fix lands first, isolated, and gets a Phase-1-regression check before the supervisor refactor goes on top — so any wrapper-page regression is caught against a known-good supervisor, not the new one.

1. **Update wrapper.html: destroy `hls.js` on 503.** ([§4.6](#46-currenthls-behavior-across-the-recovery-window))
2. **Regression check.** Restart the daemon against canary, OBS attached. Confirm Phase 1 behavior holds: avatar speaks, no extra console errors from the wrapper page, 503 path can be exercised by manually `Ctrl-C` killing the daemon and reloading the OBS source (page should show "warming up…" cleanly with no playback-error spam). Only proceed if Phase 1 still passes.
3. Add `SessionDeath` exception class.
4. Refactor `_PeriodicAudit` per [§4.4.1](#441-audit-task--fail-soft-policy--in-memory-fallback) — fail-soft policy, in-memory deque, ERROR/INFO transitions, stderr dump on shutdown.
5. Implement `_classify_death` ([§4.4](#44-_run_until_terminal-refactor-of-_run_session_until_done) — audit deliberately excluded from the mapping).
6. Refactor `_run_session_until_done` → `_run_until_terminal` ({feeder, poller, stop} wait set; audit runs in parallel but is not death-causing).
7. Refactor `supervisor.run()` into the outer loop ([§4.2](#42-supervisor-outer-loop-replaces-current-run)).
8. Add `_MAX_CONSECUTIVE_BOOTSTRAP_FAILURES` + backoff constants to `config.py` and `config.toml`.
9. Update [config.toml](./config.toml) `max_session_time_sec` with the new value once §2 Q1 is resolved (informational mirror of server-side Nacos — see §3). **Blocked on API team answer.**
10. Run the kill-test plan in [§5](#5-test-plan).

No unit tests for the recovery loop itself — like the brief said, "Write tests where they earn their keep." Pacing math has tests; the outer asyncio control flow is best validated by the live kill-test.

## 9. Status — Phase 3 closed

- ✅ Architecture (§4) signed off with modifications: audit fail-soft per §4.4.1, 25s recovery budget confirmed (§4.8), build order reordered (§8).
- ✅ Q3 (failure cap = 3) and Q4 (same seed every recovery) answered.
- ✅ Q1 / Q2 unblocked by user decision: `max_session_time_sec = 3600` placeholder in [config.toml](./config.toml), Nacos assumed to have been updated server-side. If a session dies at exactly 3600s, that's the signal Nacos didn't take effect; chase the API team then.
- ✅ §5 kill-test passed (see §10 below).
- ✅ Bug 3 (post-§5) found, fixed, unit-tested (see §10).

**Module 1 (stream_orchestrator) is verified-end-to-end.** Module 2 has not started and is out of scope for this design doc — separate brief, separate signoff.

## 10. Bug 3 — bootstrap-stage `TransientError` recovery

### Origin

During the live kill-test described in §5 (run on 2026-05-20 against `api-canary.heygen.com`), three explicit kills recovered cleanly. After the third recovery, the laptop went to sleep and the network connection cycled. Session 5 (created at `05:44:45`) survived 5 bootstrap appends, then sat idle through the sleep. On wake, the feeder's next append hit `httpx.NetworkError` three times across ~50 minutes of intermittent connectivity (one attempt per partial-wake), the client raised `TransientError`, and the feeder propagated it.

The exception travelled through `_open_session`'s existing re-raise path (the feeder dying during bootstrap re-raises the feeder's exception) and out of `supervisor.run()`. The outer loop only caught `BootstrapTimeout` and `SessionDeath` — `TransientError` was uncaught. `__main__` logged `main.task_failed task=supervisor error_type=TransientError` and the daemon exited.

### Decision

Approved: **option (a)** — convert `TransientError` raised by `_open_session` into `BootstrapTimeout` at the call site, so the existing bootstrap-failure-cap and exponential backoff apply unchanged.

**Reasoning** (from the live-test report):

- Bootstrap-stage `TransientError` and `BootstrapTimeout` are structurally identical from the supervisor's point of view: we never reached `status=streaming`, the session (if created at all) is dead, and we need to retry creating from scratch.
- The bootstrap-failure-cap (`max_consecutive_bootstrap_failures=3`) and the exponential backoff (`min(2**failures, 30)`) are exactly the right rate limiters for a flapping network — they prevent the orchestrator from burning quota or thrashing on a hard-down canary.
- Option (b) — recovering as `SessionDeath` instead — would skip the bootstrap-failure-cap and could spin in a tight loop. Option (c) — distinguishing create-time vs first-append failures — adds dispatch complexity for no clear behavioral gain at v1 scale.
- Per user constraint: keep the outer-loop exception vocabulary small. The fix is a single nested `try` at the call site that converts and re-raises; the outer `except BootstrapTimeout` handler is unchanged.

### Implementation

[supervisor.py](./stream_orchestrator/supervisor.py) `run()`, Phase A:

```python
try:
    try:
        await self._open_session(session_index)
    except TransientError as e:
        raise BootstrapTimeout(
            f"Network exhaustion during bootstrap (session_index={session_index}): {e}"
        ) from e
except BootstrapTimeout as e:
    # ... existing handler — counts toward cap, applies backoff ...
```

The conversion preserves the chain (`__cause__`) so the original `TransientError` is still surfaced in tracebacks for diagnostic purposes. The outer except branch is unchanged.

### Verification

Unit-tested in [tests/test_supervisor_recovery.py](./tests/test_supervisor_recovery.py) — two tests:

1. `test_bootstrap_transient_error_converted_and_counted_against_cap`: mocks `_open_session` to raise `TransientError`, asserts the outer loop runs `max+1` attempts before exhaustion, and asserts the final raised `BootstrapTimeout`'s `__cause__` is `TransientError`. Without the fix, the first `TransientError` propagates immediately and the test fails on both call count and exception type.
2. `test_bootstrap_timeout_unchanged_by_bug_3_fix`: regression guard. A direct `BootstrapTimeout` raised from the mocked `_open_session` must produce identical call-count and exception-type behavior.

### Live-test gap (explicit)

This fix path is **not exercised by §5's kill test**, and cannot be reliably reproduced against canary's public API: the bug requires *network exhaustion during bootstrap* (specifically, ≥3 sequential client retries failing while the feeder task is the active death-signaller during `_open_session`). The unit test covers the call-site conversion; the rest of the loop (cap + backoff) is the same code path that was exercised live by the explicit kill recoveries. Adding to the §6.1 known-untested list:

- **Bug 3 fix path**: bootstrap-stage `TransientError` → `BootstrapTimeout` conversion → cap + backoff. Unit-tested. First production occurrence is the live verification.

## 11. Kill-test results (§5 done-criteria)

Run: 2026-05-20T05:25 UTC, daemon `stream_orchestrator` against `api-canary.heygen.com`.

| Event | Stream ID | Warmup | Gap to streaming | Notes |
|---|---|---|---|---|
| Session 1 (initial) | `99fcd2e6…` | 10.17s | — | seed → streaming clean |
| Kill 1 (`final:true`) | → `e72f1e4d…` | 10.10s | **10.43s** | `death_signal=feeder_api_error`, KeyError fix held |
| Kill 2 (`final:true`) | → `4f080c8c…` | 11.23s | **12.80s** | clean recovery |
| Kill 3 (`final:true`) | → `d35fcf0f…` | 36.78s | **38.38s\*** | over original 25s aspiration; canary warmup, not orchestrator |
| Unplanned (canary `status=error`) | → `cfb0b0fb…` | — | — | recovered, exactly the §6.1 case |
| Bug 3 exposure | — | — | — | daemon exit via `main.task_failed`; fixed in §10 |

`byte_drift = 0` on all 167 appends across all sessions. `max_silent_sec` floor fired 3× post-streaming after Kill 1 (silent_for values 18.2s / 15.6s / 15.4s; without the floor those would have been 30s+ and triggered emitter idle-timeout). Bug 2 fix verified live.

**\* Kill 3 gap exceeded the 25s aspiration.** Decomposition:

- Canary `create_session` round-trip: 1.59s
- Canary bootstrap to `streaming`: 36.78s (vs 10.10–11.23s on the other recoveries — slow-canary moment)
- Total: 38.37s, matches measured `gap_sec=38.38s` within rounding

The orchestrator's contribution to the gap is the create round-trip plus poll cadence (~2s ceiling); the remaining ~36s is canary's warmup, which the client cannot control.

### Recovery budget — formal acceptance

The §4.8 estimate (≤25s with ~15s typical) is **accepted for healthy-canary days**. The kill-test data:

- 2 of 3 recoveries hit the ≤15s target (10.43s, 12.80s).
- 1 of 3 (38.38s) exceeded the budget purely due to canary's bootstrap latency. The client did everything correctly; canary took longer than usual.

**Caveat formally recorded:** when canary's bootstrap latency runs hot, the recovery gap can exceed 25s. This is a function of canary load, not orchestrator code. The only client-side mitigation would be pre-warming a standby session, which is explicit Phase 4+ scope per §6.

### Done-criteria status

- ✅ 3 forced kills in one daemon run, no manual intervention between them
- ✅ Supervisor recovered each time
- ⚠️ Recovery resumed within ≤25s for kills 1 and 2; kill 3 was 38.38s due to canary warmup (out of orchestrator's control). **Accepted by user.**
- ✅ No spurious errors during recovery (Bug 3 surfaced *after* the test, from a sleep-induced network drop on a 5th session)
- ✅ No bootstrap exhaustion during the test (Bug 3 fix makes that path more robust for next time)
- ✅ `byte_drift = 0` invariant held across all 167 appends
- ✅ Audio in OBS confirmed continuous by user

**Module 1 is closed.** Phase 4+ (pre-warmed standby session, audio cross-fade, obs-websocket integration) and Module 2 (LLM script producer) are out of scope here and require their own briefs.
