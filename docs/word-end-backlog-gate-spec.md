# Spec — #2: word_end−currentTime backlog gate

**Status:** proposed (2026-06-04). Supersedes the #1 bleeding-stop (estimate-based gate).
**One-line:** replace the open-loop runway estimate with a single closed-loop signal — the real TTS'd-audio backlog measured in media time — so the avatar neither starves (dead-air) nor drifts (words-ahead growing), for runs of hours/days.

---

## 1. Why (verified this session, prod session `9665e30e…` / `9bf50ff…`)

- **HeyGen renders ~real-time, holds only ~0–4s of decoded video** (KVS view duration 0–3995ms). You cannot buffer ahead on its side; the only protection against dead-air is feeding text continuously.
- **The words stream gives per-word `start`/`end` in media time.** `latest_word_end` = HeyGen's *real* TTS'd position. Measured: it **trails our SEND by ~10s** (pipeline latency) and **leads the player's `currentTime`** by the backlog.
- **The true backlog is `B = latest_word_end − currentTime`** — both in media time, so immune to wall-clock stall-drift, and accurate per-voice (it already contains this persona's real pace + every `[pause]`). No rate constant to guess.
- **#1 (estimate gate)** stopped the dead-air but the queue drifts: `B` grew 34→98s over 11 min because we feed against the *wall clock*, so every second the player falls behind (HeyGen render hiccups, ~2s every ~48s) we send one more second past it.
- **Pipeline latency push→playable ≈ 10–12s measured** ⇒ the gate floor must be ≥ ~15–20s, or a top-up can't land before the player drains. This is *exactly* why the old 45s send-gap froze the avatar.

## 2. The invariant

Keep `B = latest_word_end − currentTime` within `[FLOOR, CEILING]`:
- `B < FLOOR` → **push** (anti-starve).
- `B ≥ CEILING` → **hold** (anti-drift).

`FLOOR` must be ≥ the push→playable latency + margin. **Defaults (validate live): `FLOOR = 20`, `CEILING = 35`.** With scene-sized pushes (~8–24s) `B` oscillates ~`[FLOOR, FLOOR+scene]` ≈ `[20, 44]` — bounded, vs. the 98s-and-growing today. (To tighten the upper bound, sub-chunk pushes — see §6.)

## 3. Why `B` self-handles the freeze trap (the thing that killed every prior attempt)

**VERIFIED against `trace/timeline.jsonl` (2026-06-04):** across all 8 render-hiccup freezes in the run (currentTime frozen 1.3–4.0s), `B` never collapsed — it stayed at **28–71s** the whole time. In 5/8 windows `word_end` kept climbing (+5 to +9s, TTS racing ahead); in 3/8 it was flat (already far ahead, no new text that instant). Either way the backlog stayed deep → gate holds. So:

- **Render hiccup** (HeyGen has backlog, render paused): `currentTime` frozen, `word_end` already far ahead and stays ahead → `B` stays high (≥29s observed) → **hold** (correct — sending more can't speed up render).
- **Text starve** (we stopped feeding, render caught up): `word_end` frozen at the last sent word, `currentTime` advances to it → `B → 0` → **push** (correct).

So `B` distinguishes the two stall cases that `cumulative − currentTime` could not, and needs **no** `_player_clock_stalled` heuristic. The old `max(cumulative, word_end) − currentTime` re-anchored to our over-send (`cumulative`), which inflated the runway during a stall and withheld pushes into dead-air. Dropping `cumulative` removes that failure mode. (Nuance vs. an earlier claim: `word_end` does not *always* climb during a hiccup — but `B` staying high is what matters, and that is the verified outcome.)

## 4. Implementation — single change point in M1

### 4a. `stream_orchestrator/http_server.py :: _direct_runway_snapshot` (~L441–517)
Return `runway_sec = B`, with fuses:

```
if anchor missing / age>2000ms      → player_clock_ready=False   (UNCHANGED: cue-timing gate; push rejected 409)
elif latest_word_end_sec == 0       → runway_sec = producer_estimate   (warmup, no words yet)
elif word_end stale (fuse engaged)  → runway_sec = min(producer_estimate, CEILING), source="producer_estimate_fuse"
else                                → runway_sec = max(0, latest_word_end_sec − anchor.sample_video_current_time_sec), source="player_backlog"
```
Always keep `producer_estimated_runway_sec`, `buffered_word_end_sec`, `player_clock_current_time_sec` as fields (telemetry + fuse).

**Fuse details (from review):**
- **Engage:** `now − latest_word_end_at_monotonic > WORDS_STALE_SEC` (`= 25`; also engages on warmup, `latest_word_end_sec == 0`). **Calibrated from the 2026-06-04 live run: 8s was too tight** — HeyGen emits words in BURSTS with ~11-16s gaps, so 8s tripped the fuse ~86% of the time and ran the gate on the (often-negative) wall estimate. B self-handles a burst gap (word_end frozen, B drains against advancing currentTime, recovers on the next burst), so the fuse must only fire on a genuine >25s outage.
- **Clamp (R-S4) — SHIPS in v1:** in the fuse branch, `runway_sec = min(producer_estimate, _FUSE_CLAMP_SEC≈CEILING)` so the high-water cap still bounds the queue even when `word_end` is stale and the estimate has drifted low (otherwise a sustained SSE outage re-opens the #1 over-push drift).
- **Hysteresis (R-S3) — DEFERRED:** the clamp makes a fresh/stale flap benign (both signals then sit in the same bounded `[0, CEILING]` range, so the gate can't push-storm). The 8s engage threshold already prevents *rapid* flap. Add stateful hysteresis (sustained-fresh before leaving fuse) only if a live soak shows fuse flap on a jittery SSE.

### 4b. `stream_orchestrator/session.py :: Session`
Add `latest_word_end_at_monotonic: float = 0.0`, stamped in `_proxy_words_sse` (`http_server.py` ~L1648) right where `latest_word_end_sec` is updated. Needed for the staleness fuse in 4a. (Resets per session, like `latest_word_end_sec`.)

### 4c. Showrunner — band retune + ONE required logic change
Read-sites that need **no change** (verified — they read `heygen_runway_sec`/`runway_sec`, which now = `B`): `buffer_policy.decide_buffer_actions` (L119), `runtime.push_next_if_needed` (L165), the `above_cap`/`critical` reads in `_wait_until_runway_low` (L5368).

Band retune:
- `showrunner/buffer_policy.py`: `heygen_push_below_sec 30→FLOOR(20)`, `heygen_target_high_sec 55→CEILING(35)`.
- `showrunner/autonomous_loop.py _Config`: same two defaults; launch script `scripts/03-run-autonomous-show.sh` env defaults.

### 4d. REQUIRED logic change — `_effective_runway` must be simplified ATOMICALLY with 4a (review R-S2/R-S4)
This is **not** optional and **not** "no structural change." Today `autonomous_loop._effective_runway` (L5273) returns `min(gate_runway, producer_estimate)` when `_player_clock_stalled`. After 4a, `gate_runway = B` while `producer_estimated_runway_sec` is still returned as a telemetry field — so the old `min` would let a **false-low estimate force a needless push** (estimate reads 5s while B correctly reads 30s → push → drives B to the cap → oscillation). 
- Change `_effective_runway` to: **if `runway_clock_source == "player_backlog"`, return `B` directly** (ignore the estimate); only fall back to the estimate when the source is the fuse. Drop the `_player_clock_stalled` branch.
- **Ordering constraint:** 4a (M1 returns B) + 4b (Session timestamp) + 4d (`_effective_runway`) must land in the **same deploy**. If 4a ships without 4d, the `min` recreates the #1 over-push; if 4b is missing, the fuse reads "always stale" and the gate is stuck in fuse mode.
- Keep `runway_gate_max_wait_sec` timeout-escape force-push as a backstop (rarely fires now).
- Net: from "3 runway formulas + 2 clock sources + stall detection" → "**1 signal (B) + 1 fuse.**"

### 4e. Decouple text-push from anchor freshness (review R-S3#3 — pre-existing latent dead-air path)
`runtime.push_next_if_needed` (L169) and `push_segment` (L904) hard-block ALL pushes when `player_clock_ready is False`, and `force` does **not** bypass it. Today this is low-probability: the wrapper samples the anchor on a timer, so during a render hiccup the *sample* stays fresh (only the `currentTime` value freezes) → `player_clock_ready` stays True. The real exposure is a genuine anchor outage (OBS tab backgrounded, wrapper reload) lasting >2s — then no push lands and the timeout-escape can't rescue it. **Recommended hardening (can be a follow-up):** the text push itself does not need a fresh anchor — only cue/marker *scheduling* does. Make the `player_clock_ready` guard advisory for the push (log, allow) and let `word_tracker` wait for an anchor before firing cues. Flagged here because the tighter FLOOR leaves less buffer to absorb such a block.

## 5. Cues / markers ride along unchanged
- Pushes stay **scene-sized**: one push = `segment.compiled.spoken_text` + its `markers`; `on_segment_pushed` (runtime.py:226) arms `word_tracker` per segment. Char-offset anchoring is untouched.
- The gate change only moves *when/whether* we push, never the push payload or marker offsets.

## 6. Optional polish (NOT v1) — tighter band via sub-chunking
To bound `B` to `[FLOOR, CEILING]` exactly (rather than `[FLOOR, FLOOR+scene]`), split a scene's HTTP push into ~8–10s deltas while calling `set_active_segment` **once** per logical segment (chunking the wire bytes is decoupled from marker tracking — confirmed). Defer until we see whether `~[20,44]` words-ahead is acceptable for chat latency.

## 7. Telemetry & live verification
- Log on every gate decision: `B`, `latest_word_end`, `currentTime`, `source (player_backlog|fuse|warmup)`.
- Re-run, pull `trace/timeline.jsonl` + `media.jsonl`, confirm:
  1. `B` stays bounded in ~`[FLOOR, FLOOR+scene]`, **not growing** (the §1 regression gone).
  2. **No `buffer→0` freezes** (media.jsonl), starvation_watchdog never fires.
  3. Fuse engaged 0× (or only on a real SSE drop).
  4. Measure actual push→playable latency; if > FLOOR−margin, raise FLOOR.

## 8. Risks & mitigations
| # | Risk | Mitigation |
|---|---|---|
| R1 | Words SSE intermittent → `B` / fuse flaps → push storm | monotonic `word_end` max + fuse **hysteresis** (§4a) + fuse **clamp to CEILING** (§4a) + M1 `starvation_watchdog` backstop |
| R2 | `FLOOR` too low → starve if pipeline latency spikes | conservative default (20); validate live (§7.4); FLOOR is a knob; timeout-escape force-push remains |
| R3 | `currentTime` anchor reset (HLS seek) → `B` spikes | existing backward-jump rejection in `session_clock` (`_BACKWARD_JUMP_REJECT_SEC=2.0`); clamp `B ≥ 0` |
| R4 | Slow transitions (navigate up to 63s) with empty queue → gap | planner keeps deque deep (8–10 scenes observed); existing bridge covers transitions; orthogonal to the gate |
| R5 | Timeout-escape (`runway_gate_max_wait_sec=90`) silenced while `B ≥ CEILING` (review R-S2#2) | correct resting state (drain expected); but reset `wait_started_at` when returning from the `above_cap` branch so each 90s window is independent — don't let a stuck-high B suppress the escape indefinitely |
| R6 | Anchor outage >2s (backgrounded tab) 409-blocks all pushes, not bypassed by force (review R-S3#3) | §4e decoupling (follow-up); low-probability in normal OBS operation (sample stays fresh through render hiccups); `starvation_watchdog` is the ultimate backstop |

## 9. Test plan
- **Unit (`test_direct_producer.py`):** `runway_sec == B` when words fresh; fuse → `min(producer_estimate, CEILING)` when `word_end` stale >8s; fuse **hysteresis** (one recovered word event does not leave fuse mode); warmup uses estimate; `B` clamped ≥0; `player_clock_ready` unchanged.
- **Unit (`test_autonomous_loop.py`):** `_effective_runway` returns `B` directly when `source=="player_backlog"` (does NOT min with a low `producer_estimate`); falls back to estimate only under the fuse source.
- **Unit:** gate pushes when `B<FLOOR`, holds when `B≥CEILING`.
- **Integration:** both suites green.
- **Live:** §7.

## 10. Rollback
Single point: revert `_direct_runway_snapshot.runway_sec` to `producer_estimate` (the #1 state) + revert the two band knobs + revert the `_effective_runway` change (they land together — §4d). No data migration.

## 11. Review status (adversarial pass, 2026-06-04)
**Verified true:** the three read-sites (buffer_policy L119, runtime L165, loop L5368) all key on `heygen_runway_sec`/`runway_sec`; `latest_word_end_sec` is session-scoped and resets on rotation; the §3 freeze-behavior (B stays high through render hiccups) confirmed against `timeline.jsonl`; `session_clock` backward-jump rejection exists.
**Incorporated:** §3 reworded to the verified outcome (not the over-stated "word_end always climbs"); §4a fuse **hysteresis** + **CEILING clamp**; §4c/§4d corrected (the `_effective_runway` `min` is a REQUIRED, atomically-landed change, not "no change"); §4e text-push/anchor-freshness decoupling (follow-up); R5/R6 added. Open item to validate live: actual push→playable latency vs `FLOOR` (§7.4).
