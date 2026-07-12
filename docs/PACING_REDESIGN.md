# Pacing v2 — honest instruments, explicit regimes

> 2026-07-12. Successor spec for the runway/gate system, designed from 30 days of
> traced failures + 24 h of per-10s flight-recorder data. Goal: **production-reliable
> pacing whose every decision is explainable from recorded inputs**, with no sentinel
> values masquerading as measurements (the fuse's fake 60) and no math that silently
> breaks when the backend does (the clock-reset 450s readings).

## 1. What the current system gets wrong (from live data, not theory)

1. **The fuse is a lie by construction.** When words go stale, `direct_runway_snapshot`
   returns a clamped number (≤60) that downstream gates must special-case-ignore
   (c43cee9). A measurement that exists to be ignored is a flag, not a number.
2. **`B = word_end − currentTime` breaks on player rebuilds.** Stall recovery creates a
   fresh player whose `currentTime` restarts near 0 while `word_end` keeps growing —
   recorded readings of 200–450s that mean nothing. Root cause: the two counters stop
   sharing a timeline, and nothing detects that.
3. **Failure regimes are implicit.** "Instrument healthy", "instrument broken but
   session alive", and "session dead" produce different accidental behaviors
   (band-pacing / 90s drip via bypass / drip-forever) with no explicit state, no
   hysteresis, and no logging of transitions. Diagnosis requires archaeology.
4. **No dead-session cutoff in the pusher.** In the quota-kill regime the drip deposits
   text forever into a buffer nothing consumes (harmless in bytes, but noise, and it
   masks deadness).

What the current system gets **right** (keep all of it): the 20/35 band on the real
backlog (proven flat 21–28s across healthy sessions), the pending-speech ceiling, the
M1-side second gate, min-of-two-signals hunger detection, and "never fully starve TTS
while the session might be alive" (the June crashes must never come back).

## 2. The new math

### 2.1 One honest primary signal: the words-timeline backlog

```
spoken_edge   = latest word_end from the words feed          (media seconds)
played_edge   = session-clock-mapped player position          (media seconds)
B             = spoken_edge − played_edge                     (buffered speech ahead of the viewer)
```

Identical to today's B — but with **validity guards** instead of a fallback number:

```
B is VALID iff:
  words_age   ≤ 25 s                      (feed fresh)
  clock_age   ≤ 3 s                       (anchor fresh)
  same_epoch  (see 2.2)                   (both counters on one timeline)
  0 ≤ B ≤ B_MAX (=120 s)                  (physically plausible)
```

When B is invalid, **no substitute number is produced.** The gate receives
`B = None` plus the *reason* — and regime logic (2.3) takes over. The fuse dies.

### 2.2 Timeline epochs — the fix for the 450s corruption

The session clock keeps an **epoch counter**. A new epoch starts when:
- the session_id changes (already handled today), OR
- the player anchor jumps backward > 5 s, OR the wrapper reports a rebuild
  (`client_id` change / recovery beacon).

`played_edge` and `spoken_edge` are only subtracted **within one epoch**. On an epoch
change, B is invalid until the words cursor re-pins (first word observed post-epoch) —
typically a few seconds. This turns the silent 450s corruption into an explicit,
logged `epoch_changed → B invalid (repinning)` interval. (This is also the §6.5
cue-desync fix at the measurement layer.)

### 2.3 Explicit regime state machine (hysteresis, logged transitions)

```
             B valid & fresh                 B invalid > 20 s
   ┌──────────┐  ────────────►  ┌──────────┐ ────────────►  ┌───────────┐
   │ MEASURED │                 │ REPINNING│                │   BLIND   │
   └──────────┘  ◄────────────  └──────────┘ ◄────────────  └───────────┘
        ▲            B valid 2 consecutive reads                  │
        │                                                         │ dead-edge OR pending-cap
        └───────────── session rotated (new id) ◄─────────────┌───────────┐
                                                              │   DEAD    │
                                                              └───────────┘
```

- **MEASURED** (instrument healthy): push when `B ≤ 20`; hold when `B ≥ 35`.
  Unchanged, proven.
- **REPINNING** (brief, after epoch change / words hiccup): hold pushes up to 20 s —
  no decision on garbage inputs. Prevents both over-push and panic-drip during the
  few seconds after a recovery.
- **BLIND** (instrument down > 20 s, session presumed alive): **explicit metronome
  drip** — one segment (≤ ~300 chars ≈ 20 s speech) every `DRIP_SEC = 30 s`, hard-capped
  by the pending-speech ceiling (unspoken backlog ≤ 90 s of estimated speech). This
  formalizes today's accidental 90 s drip with 3× better anti-starvation margin, and
  every drip push is logged `regime=blind`. (30 s chosen: TTS starvation fired at
  ~30 min dry in June — a 30 s cadence keeps ≥ 60× margin while wasting ≤ 90 s of text
  on a dead session.)
- **DEAD** (dead-edge: `session age − played_edge > 300 s`, or pending-cap reached with
  words silent, or zombie/quota signatures): **stop pushing entirely**; the zombie
  auto-rotate / churn backoff owns recovery. Text is script, not sacrifice.

Transitions emit obslog events (`pacing.regime_changed`, from→to, reason) and the
regime is stamped on every segments row — every push decision becomes auditable
after the fact.

### 2.4 The M1 gate mirrors the same rules

`/producer/push_segment` returns the regime + validity in its snapshot; its 409 uses
the same B-validity logic (no more "runway_above_threshold" verdicts computed from an
invalid B). One source of truth: `session_clock.py`.

## 3. Why this is production-reliable (the testing story)

1. **Replay tests against recorded reality.** The flight recorder gives us per-10s
   inputs for three real archetypes: healthy (`ac77d930`), KVS-wedge (`f4906cb5`),
   quota-kill (`da1189d4`). The state machine is a pure function of these inputs —
   replay each session's samples through it and assert:
   - healthy → MEASURED ≥ 99% of minutes, band 20–35 respected, push cadence matches
     the recorded ~150-push profile;
   - wedge → epochs detected at each recovery, zero B readings > 120 accepted,
     BLIND drip cadence 30±5 s, pending-cap never exceeded;
   - quota → DEAD entered within 6 min of the abort, pushes stop, no starvation
     (session was unrecoverable anyway).
2. **Property tests**: for arbitrary (words, clock, epoch) event sequences —
   never push with B ≥ 35 valid; never > `DRIP_SEC + ε` between pushes while
   BLIND and under cap; never push while DEAD; regime always single-valued.
3. **The June regression suite** (1377 tests incl. the fuse-era cases) must pass with
   the fuse paths deleted — the BLIND regime must satisfy every anti-starvation
   assertion the fuse bypass was written for.
4. **Shadow mode first**: ship the state machine computing + logging regimes
   *alongside* the current gates for ≥ 48 h (`pacing.v2_shadow` events, zero behavior
   change), diff its decisions against the live ones, then flip
   `pacing_v2_enabled = true` in config.

## 4. Blame boundary instrumentation (already shipping)

- `segments.first_word_utc` → push→spoken latency per segment (c47761e).
- HLS playlist prober → `samples kind='hls'` media-sequence advancing: **backend
  stopped producing** vs **our player failed to play** becomes a recorded fact.
- Dead-edge fault (`heygen_render_dead`) in minute_health.

## 5. Out of scope (tracked elsewhere)

Credits/quota-hold leak (HeyGen billing), KVS egress failures + worker-15 (HeyGen
infra escalation), OBS blind spot in restart-stack (HANDOFF §10.1), obs_heartbeat
rotate-not-reload rework (§10.2).
