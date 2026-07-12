# 2026-06-04 Soak RCA + Sync Redesign

**Status:** proposal
**Author:** investigation from the 2026-06-04 Mac-Mini soak logs
**Scope:** root-cause analysis of the full-day soak (7 log snapshots) + the simplest redesign that fixes the visible failures.

Every number below was read out of the actual logs in `~/Downloads/livestream-*` and cross-checked
against Datadog (`api_service`, `temporal-avatar-realtime-inference-worker`) and Temporal
(`AvatarRealtimeWorkflow`, namespace `heygen-prod.stthz`). Where a claim is server-side it says how it was
verified. Repro queries are in the appendix.

---

## TL;DR

1. **The pacing core is healthy.** Real runway (`runway_sec` = word_end − currentTime) held a median ~35s,
   **never hit 0**, `byte_drift` stayed 0, and `/text` was accepted (202) whenever the session was alive.
   **Do not touch the runway / push-gate / max_in_flight knobs.** They are not the problem.

2. **Almost every visible failure traces to one engine: session instability → M1 churn → the
   showrunner↔M1 sync connections break.** When that happens the avatar keeps talking (TTS is server-side,
   fed by `/text`) but the browser freezes (cues stop firing), and the show gets stuck re-roasting the same repo.

3. **Two different session-death causes, one per endpoint:**
   - **PROD** (`api.heygen.com`, ~06:39–13:23 local): the **owner_space 30-minute TTL bug** — `/text` starts
     returning **404 at exactly create+30min**, the emitter starves, the avatar freezes. Fixed by
     experiment-framework PR #38633, which is **not on prod**.
   - **CANARY** (`api-canary.heygen.com`, ~13:23–21:34 local): owner_space is **fixed** (sessions ran 60min,
     zero `/text` 404), but canary is **flaky to bootstrap** — sessions fail to provision HLS, M1 exits, launchd
     respawns it (~12 restarts in the evening), and each restart breaks the cross-process sync.

4. **The simplest durable fix is to stop syncing the browser to per-word timestamps across two processes.**
   Drive the browser **at the segment level** (navigate/scroll/highlight when a segment starts speaking, on a
   local schedule, ±1–2s slop). This deletes the most fragile, bug-densest code in the system and removes the
   entire class of "browser frozen while the avatar talks."

---

## 1. What actually ran today (verified coverage)

Seven snapshot folders in `~/Downloads`. The M1 logs are cumulative within an endpoint era, so the two master
logs below cover the whole day with one ~35-min gap at the manual cutover:

| Snapshot (local save) | M1 log | Covers (local) | Endpoint |
|---|---|---|---|
| `run-…063944` → `…121550` | `launchd/heygen-stream-m1.stdout.log` | 06:39 → 12:15 (nested subsets) | PROD |
| `livestream-canary-fix-…162521` | **`orchestrator.log`** (master) | **06:39 → 16:25** | PROD → **canary at 13:23** |
| `livestream-…213457` | **`orchestrator.log`** (master) | **17:00 → 21:34** | CANARY |

- **Prod→canary switch:** first `INFO boot api_base_url=…api-canary` at **20:23:46Z (13:23 local)**.
- **Coverage gap:** 16:25 → 17:00 local = the manual cutover/snapshot window (not a data gap of interest).
- **The evening canary run is the *newest* code:** `starvation_watchdog.recovery_triggered` = **0** there vs
  **174** in the daytime → the watchdog was disabled and the remote_gone-on-404 fix was live in the evening.
  Conclusion: **the frozen-browser, repetition, and bootstrap-churn problems are present in the current code**,
  not old-code artifacts.

---

## 2. Verified failure taxonomy

### A. Session death / churn — the engine (server-side)

**PROD: owner_space 30-minute TTL bug.** Sessions froze at create+30min, every time:

| Session | live | froze | Δ |
|---|---|---|---|
| `d7a48ec9` | 14:12:46 | 14:43:13 | 30:27 |
| `fee7ed2b` | 15:27:33 | 15:57:19 | 29:46 |
| `d215d381` | 16:00:19 | 16:30:37 | 30:18 |
| `b8f78166` | 16:49:16 | 17:18:58 (404) | 29:42 |
| `bbd662a7` | 19:13:26 | 19:42:56 (404) | 29:30 |
| `bf063357` | 22:24:51 | 22:54:46 (404) | 29:55 |

Verified server-side for `d215d381` (Datadog `api_service`): `POST /text` = **202 until 16:29:20**, then
**404 NOT FOUND ×36 from 16:29:58** (create+30min). TTS `_process_batch` stopped 16:29:53; `Wrote bytes to
Kinesis Video` stopped 16:31:19; then `S3 object not found: tts_stream/d215d381/*`. Temporal: workflow
`CANCELED`, **alive 15:59:44 → 16:49:05** — i.e. it kept *running while frozen* (the owner_space **Redis key**
expired, not the workflow). This is exactly PR #38633.

Client blast radius on prod (master `orchestrator.log`): `producer.push_segment_failed` **517** (client
hammering the 404'd session), `starvation_watchdog.recovery_triggered` **174**,
`starvation_watchdog.finalize_failed` **168** — the **finalize-loop**: the watchdog tried to kill the frozen
session but the finalize `append(final=True)` itself 404'd, so it re-fired every ~13s. Temporal confirms the
cost: `d215d381` frozen 16:30 but not rotated until 16:49 = **~18 minutes of dead air per freeze**. (The
remote_gone-on-404 fix, commit `1769bc4`, collapses this to a ~20s rotation; it was live in the evening.)

**CANARY: owner_space fixed, but bootstrap-flaky.** Verified for `08f0564c` (Datadog): `/text` =
**202 ACCEPTED ×192 across the full 60 minutes, zero 404s**; Temporal alive 00:19:27 → 01:21:05 (~61min, clean
rotation near the ~1h cap). But: `poller.bootstrap.hls_provision_timeout` **11**, `supervisor.bootstrap_failed`
**11**, `supervisor.bootstrap_exhausted` **1** → M1 exits → launchd respawns → **12 `INFO boot` lines** in the
evening. One session (`6a469ab9`) took **36.5 min to provision HLS** (Temporal alive 02:58:07, streaming only at
03:34:40) — pure canary inference-worker degradation.

**Both endpoints:** `session_clock.backward_jump_rejected` **617 prod / 150 canary** — `currentTime` reset
backwards on HLS stalls/rotations (the guard rejects the sample so it doesn't poison the anchor; high volume =
frequent player-clock disruption).

### B. Cue desync → "avatar talks, browser frozen" (client-side)

The browser is a separate OBS source from the avatar. The avatar audio is fed server-side via `/text`→HeyGen
TTS and is **independent** of cue firing. Cues only fire if `word_tracker` (in the showrunner) is both
**connected** to M1's `/producer/words` SSE **and** able to align the pushed text to the incoming words. Two
failure modes, both observed:

1. **`word_tracker.connection_failed` ×1978** — the words SSE to M1 drops and retries ~1×/sec. **~1963 of these
   are one ~33-min outage, 12:47–13:20 local**, i.e. the manual prod→canary cutover when M1 was down. Smaller
   clusters (15:2x, 18:5x, 19:4x) are session rotations. No connection → no words → no cues → frozen browser.
   Companions: `autonomous_loop.runtime_status_failed` **3957**, `push_exception` **521**,
   `producer_words.unexpected_error` **7** (M1-side SSE proxy).

2. **`word_tracker.prefix_timeout` ×96** — even when connected, word-alignment fails when the episode author
   streams many scenes fast and the loop fires `push_budget_bypassed_for_audio` **×595** (over-pushing past the
   in-flight cap to avoid audio gaps). `word_tracker` then `segment_swapped` **without firing the segment's
   cues**. Confirmed at 19:28 local: 7 scenes streamed → bypass in_flight=4,5 → `prefix_timeout` →
   `segment_swapped`. In the 02:30Z bucket: **28 pushes, 0 cues**, while Datadog shows the session fed 202. This
   is the precise "avatar narrates all the sections while the browser sits frozen" symptom.

Net cue failure: `browser_failure_alarm` **804–918**.

### C. Repetition / stuck show (client-side)

- `episode_stream_opened` = **298 episodes, 193 distinct repos**, but **`heygen-com/hyperframes` opened 24×**
  (next: `ollama` 8, `higgsfield` 6). hyperframes is the **seed / chat-request repo** and it re-opens
  *immediately on every showrunner boot* (06:40:21 boot → 06:40:21 hyperframes) — so every restart re-roasts it.
- The **divergence family** fires constantly: `divergence_inflight_suppressed` 224,
  `divergence_transition_pending_suppressed` 147, `divergence_browse_pending_suppressed` 132,
  `episode_url_divergence_recovering` 54, `page_change_mismatch` 14, `episode_transitions_safety_timeout` 169.
  When the browser is frozen (B), its real URL diverges from the episode's intended URL → transitions get
  **suppressed** → the show can't move on → it re-roasts the current/seed repo. B and C are the same wound.

### D. Pacing core — HEALTHY (the good news, do not change)

- Real runway: 562 samples, **median 35s, min 0.35s, never ≤0**, only 4% < 5s (normal transitions). When it
  "ballooned" to 175–235s that is a *symptom* of `currentTime` freezing while we keep pushing — not a feed fault.
- `byte_drift` = 0 in 782/806 samples. `/text` accepted (202) whenever the session was alive.

### E. Content authoring — mostly fine

`cost_cap` 20 (warnings only), `scene_rejected` 2, `repair` 1, **no `planner_failure` storm**. Minor quality
degradations: `episode.under_grounded` 117, `episode.source_degraded_to_readme` 62 (couldn't fetch full source
→ README only), `episode.stream_scenes_capped` 75. The LLM/content side is **not** a soak blocker.

---

## 3. Root cause (one chain)

```
session instability
  ├─ PROD:   owner_space 30-min TTL  → /text 404 → push_segment_failed×517 → watchdog→finalize_failed×168
  └─ CANARY: bootstrap hls_provision_timeout → bootstrap_exhausted → M1 exits → launchd respawn ×12
        │
        ▼
  M1 process churn + session rotations
        │
        ▼
  showrunner↔M1 connections break
    • word_tracker /producer/words SSE drops → connection_failed×1978 → NO cues → BROWSER FROZEN
    • prefix_timeout×96 under push_budget_bypassed_for_audio×595 → cues dropped even while connected
    • runtime_status_failed×3957, push_exception×521
        │
        ▼
  browser URL diverges from episode intent → divergence_*_suppressed×570 → transitions blocked
        │
        ▼
  STUCK re-roasting seed/last repo (hyperframes ×24)   +   avatar keeps talking (TTS is server-side)
```

The avatar audio survives all of this because it is fed server-side and never depended on the showrunner↔M1
cue path. That is *why* the failure looks like "the avatar is fine but the browser is broken."

---

## 4. The redesign — segment-level browser sync (simplest durable fix)

**Delete word-level cue timing.** Today a cue fires only when three clocks and two processes agree
(`word_tracker` matches pushed text ↔ HeyGen `/producer/words` ↔ the wrapper anchor). That agreement is what
breaks (1978 connection failures + 96 prefix timeouts + 804 cue alarms). The audience does **not** need a click
to land on the exact syllable — they need the browser to be **on the repo/section the avatar is discussing**.

Proposed model:
- When a segment **starts speaking** (we already know this — it's when we push and `word_tracker.segment_queued`
  fires), execute that segment's browser plan on a **local schedule** owned by the showrunner: `navigate`
  immediately; spread `scroll`/`highlight`/`point` across the segment's estimated speech duration
  (`speech_sec_estimated`, which we already compute). Accept ±1–2s slop.
- This removes the dependency on `/producer/words` SSE and the wrapper anchor **for firing cues**. Words/anchor
  can stay for captions, which already tolerate drift.
- It deletes `word_tracker`'s prefix-matching path (the `prefix_timeout` / forced-`segment_swapped` logic) and
  makes M1 restarts non-fatal to the browser: a dropped SSE no longer means a frozen browser.

What it kills outright: the entire B failure class, and most of C (no frozen browser → URL stops diverging →
transitions stop getting suppressed).

This is a real simplification, not a feature: less code, fewer moving parts, fewer cross-process invariants.

---

## 5. Supporting fixes (small, target canary since owner_space is fixed there)

Canary is the right target — owner_space is fixed there and prod won't get the fix on our schedule. The cost of
canary is bootstrap flakiness, which we handle rather than avoid:

1. **Tolerate slow/failed bootstrap instead of exiting.** `bootstrap_exhausted` → `sys.exit` → launchd respawn is
   the churn engine on canary (12 boots). Raise the bootstrap patience / retry the *same* create longer before
   giving up, so one slow 36-min provision doesn't trigger a respawn storm. Fewer M1 exits = fewer sync breaks.
2. **Co-supervise M1 + showrunner as one unit** (or have the showrunner detect an M1 restart and cleanly
   re-establish, which it partially does via `1769bc4`/`7cd0cc1`). With segment-level sync this is low-stakes,
   but it removes the cutover-style 33-min cue outages.
3. **Repetition guard:** don't open an episode for a repo roasted in the last N episodes / last hour; **clear the
   seed and chat request after first use** so a restart doesn't re-roast hyperframes. Retire the
   `divergence_*_suppressed` machinery once the browser stops freezing (it exists to paper over B).
4. **Keep:** the disabled starvation watchdog and remote_gone-on-404 (`1769bc4`) — both correct and already live.

---

## 6. Explicitly do NOT change

- Runway / push-gate / `max_in_flight` / buffer-policy thresholds — verified healthy (§2D).
- The LLM persona / authoring path — not a soak blocker (§2E).
- `push_budget_bypassed_for_audio` is a *symptom amplifier*, not the disease; with segment-level sync the
  audio/sync tension disappears (executing on segment start doesn't depend on push cadence).

---

## Appendix — how to reproduce the evidence

**Logs** (`~/Downloads/livestream-canary-fix-…162521` = prod master; `…213457` = canary):
```bash
# prod 30-min deaths
grep -E "session_ready|starvation_watchdog.recovery_triggered|remote_gone" orchestrator.log
# failure taxonomy
grep -E "ERROR|WARNING" orchestrator.log | grep -oE "(ERROR|WARNING) [a-z_]+\.[a-z_.]+" | sort | uniq -c | sort -rn
# cue desync (showrunner)
grep -c word_tracker.connection_failed heygen-stream-showrunner.stderr.log   # 1978
grep -c word_tracker.prefix_timeout    heygen-stream-showrunner.stderr.log   # 96
grep -c push_budget_bypassed_for_audio heygen-stream-showrunner.stderr.log   # 595
# repetition
grep episode_stream_opened heygen-stream-showrunner.stderr.log | grep -oE "github\.com/[^ ]+" | sort | uniq -c | sort -rn
```

**Datadog** (site `datadoghq.com`):
```
service:api_service "d215d3811f5444aeae601fca7c81e8a3" "/text"   # prod: 202 → 404 at create+30min
service:api_service "08f0564cbf90424bb74e925a5f8c9a47" "/text"   # canary: 202 for 60min, zero 404
"<stream_id>"  service:temporal-avatar-realtime-inference-worker # emitter S3-not-found + KVS stop
```

**Temporal** (namespace `heygen-prod.stthz`, `describe_workflow <stream_id>`):
```
d215d381…  CANCELED  15:59:44 → 16:49:05   (frozen at 16:30; 18min dead air before rotate)
6a469ab9…  CANCELED  02:58:07 → 03:59:01   (36.5min to provision HLS — canary)
08f0564c…  CANCELED  00:19:27 → 01:21:05   (clean 61min — owner_space fixed on canary)
```
