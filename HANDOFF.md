# Handoff — pre-compaction snapshot

> Historical note: this file predates the 2026-05-22/23 `showrunner` pivot and is useful background only. For the current roadmap and active patch log, read [PLAN.md](PLAN.md) and [CHANGELOG.md](CHANGELOG.md) first.

> Written by Claude for Claude (or a fresh session) when context was about to compact mid-task. If you're a fresh instance reading this, read it in full before touching anything. It tells you what's in flight, what's frozen, what the user's discipline patterns are, and exactly what to do next.

**Last update:** 2026-05-20, mid-Phase-1-re-verification of Module 2.

---

## Project context (90 seconds)

24/7 Twitch stream of a HeyGen photo avatar that reviews open-source GitHub repos in a dry "Jon Stewart of dev tools" persona. Three modules:

- **Module 1 — `stream_orchestrator/`** — daemon that manages HeyGen Avatar Realtime v3 sessions, hands HLS to OBS via a hot-swappable wrapper page, rotates/recovers sessions, feeds placeholder corpus when no producer is connected. **Closed (Phase 1, 2, 3 done) and now FROZEN except for bug fixes.**
- **Module 2 — `script_producer/`** — separate process that fetches GitHub repo data, generates scripts via Claude API (Sonnet 4.6), and feeds them to Module 1 via the `/producer/*` HTTP endpoints. **Phase 1 — code complete, in middle of live re-verification.**
- **Module 3** — future visual layer. Not started.

**HARD RULE:** never read, grep, or reference anything in `ai-twitch-streamer/`. Different abandoned attempt; user explicitly said don't anchor to it.

**Operating environment:**
- macOS, Python 3.11+, uv-managed venvs (one per module)
- HeyGen canary at `api-canary.heygen.com`, key in `stream_orchestrator/.env` as `HEYGEN_API_KEY`
- Claude API key in both modules' `.env` files as `ANTHROPIC_API_KEY`
- GitHub PAT in `script_producer/.env` as `GITHUB_TOKEN` (fine-grained, public-read)
- The user has shared these keys in this conversation's transcript; they should rotate after this work is done

---

## What is in flight right now

**Phase 1 of Module 2 is NOT signed off.** The user explicitly rejected an earlier "signed off — canary's problem" framing. Reason: during the first live run, the avatar produced **1-3s freezes mid-word, regularly, in steady-state**. Not at session-swap boundaries. The user determined this is a defect (not v1 tolerance), traced to the HeyGen emitter's `TARGET_CHUNK_DURATION_SEC = 3.5` batcher: when Module 1 pushes single short sentences (< 3.5s of speech), the emitter's batcher waits for the next sentence to fill its window; mid-batch, the avatar plays out what KVS has, hits the live edge, and stalls 1-3s mid-word.

**The fix landed on disk** (Module 1, "frozen except for bug fixes"):

1. `stream_orchestrator/stream_orchestrator/pacing.py`:
   - Added `_EMITTER_BATCH_TARGET_SEC = 3.5` and `_BATCH_MAX_SENTENCES = 50` constants with citation comments
   - Added pure `build_batch(next_sentence, *, target_sec=..., max_sentences=...)` function that accumulates sentences via `_SPEECH_UNITS_PER_SEC=2.5` heuristic until estimated speech ≥ target

2. `stream_orchestrator/stream_orchestrator/feeder.py`:
   - Replaced `sentence = next(self._sentences); await self._session.append_text(sentence)` with `batch = build_batch(lambda: next(self._sentences)); await self._session.append_text(batch)`

3. `stream_orchestrator/tests/test_pacing.py`:
   - Added 6 new tests: pinning constant, accumulate short sentences, single long sentence returns one, max_sentences safety cap, whitespace skip, estimate_audio_seconds tied to _SPEECH_UNITS_PER_SEC
   - **43/43 tests green** (was 37; +6 new)

4. `script_producer/script_producer/config.py` + `script_producer/producer_config.toml`:
   - Deleted `runway_push_threshold_sec` field entirely (was marked legacy; now provably unused after the queue-depth-watermark fix earlier in the session)

5. `script_producer/script_producer/__main__.py`:
   - One follow-on fix: removed `runway_push_threshold_sec` from the boot-log `extra` dict (it was crashing M2 boot with AttributeError)

**Both daemons are currently stopped.** Port 8765 is free.

---

## What needs to happen next (the verification)

The user's Phase 1 re-verification criteria are explicit:

1. **Same numeric criteria as the first run, all green:**
   - Both daemons up 15+ minutes
   - Scripts flowing producer → orchestrator → avatar (≥1 feed per repo in `phase_1_repos` list)
   - `supervisor.corpus_fallback_alarm` fires at least once (organically or deliberately by killing M2 for 45s)
   - `byte_drift = 0` on every `session.append.ok` event throughout the run
   - No unrecoverable errors

2. **NEW: inter-append gap p99 must drop substantially from the previous run's 15.6s.**
   - The user said specifically: "If it doesn't, the diagnosis is wrong; flag it rather than declaring Phase 1 done anyway."
   - The script to compute this is below in §"Commands you'll need."
   - I expect p99 to drop because we're pushing fewer-but-larger batches; runway overshoots become less extreme. But the user is explicit: if it doesn't drop, surface it.

3. **NEW: user confirms by-ear during the run that the mid-word freezes are gone or significantly less frequent.**
   - This is the real test. Numbers alone don't sign off Phase 1. Same `verify-live-not-just-numbers` discipline they've drilled all session — see [memory:feedback_design_discipline](/Users/ularkimsanov/.claude/projects/-Users-ularkimsanov-Desktop-experiment-framework/memory/feedback_design_discipline.md) §5.
   - **The user opens OBS Browser Source on `http://127.0.0.1:8765/`** and listens while I drive the daemons.

---

## Commands you'll need (precise)

### Two terminals (the user drives OBS; you drive everything else)

```bash
# Terminal 1 — Module 1 (use absolute path so cwd doesn't bite you)
cd /Users/ularkimsanov/Desktop/experiment-framework/stream_orchestrator
uv run python -m stream_orchestrator
```

```bash
# Terminal 2 — Module 2 (DIFFERENT venv; absolute cwd is mandatory)
cd /Users/ularkimsanov/Desktop/experiment-framework/script_producer
uv run python -m script_producer
```

**The cwd matters** — each module has its own `.venv/` via uv. Launching from the wrong directory finds the wrong venv and the module fails to import. Both my M2 restart attempts during this session failed because of cwd issues (I'd done `cd script_producer` earlier in the same Bash session, then later issued a `uv run` command from the parent shell context and it picked up the stream_orchestrator venv).

### When driving from a Bash tool call

The Bash tool's working directory doesn't persist across calls. Always include the `cd` in the same call as the launch command:

```bash
cd /Users/ularkimsanov/Desktop/experiment-framework/script_producer && uv run python -m script_producer > /tmp/m2.log 2>&1
```

(With `run_in_background: true` for a long-running daemon.)

### Polling Module 1 health

```bash
curl -sS http://127.0.0.1:8765/healthz | python3 -m json.tool
```

Key fields you want to see:
- `current.content_source` → `producer_queue` (Module 2 is feeding) or `placeholder_fallback` (corpus is feeding)
- `current.queue_depth_sentences` → how many sentences M1's producer queue has
- `current.runway_sec` → should oscillate in [~30, ~45]
- `current.last_server_buffered_bytes` minus `current.bytes_pushed_by_us` → byte_drift, MUST be 0

### Gap p99 computation (against /tmp/m1.log)

```bash
grep "session.append.ok" /tmp/m1.log | awk '{print $1}' | python3 -c "
import sys, datetime
times = [datetime.datetime.fromisoformat(line.strip().rstrip('Z')) for line in sys.stdin if line.strip()]
gaps = [(times[i] - times[i-1]).total_seconds() for i in range(1, len(times))]
gs = sorted(gaps)
def pct(p): return gs[int(len(gs)*p)] if gs else 0
print(f'n={len(gaps)}  min={min(gaps):.2f}  p50={pct(0.5):.2f}  p90={pct(0.9):.2f}  p99={pct(0.99):.2f}  max={max(gaps):.2f}  mean={sum(gaps)/len(gaps):.2f}')
"
```

**Previous run's gap distribution (for reference):** `p50=2.68s p90=7.7s p99=15.6s max=17.7s`. Expected to drop after the fix.

### Stopping cleanly

```bash
pkill -INT -f "python -m script_producer" 2>/dev/null; sleep 2; pkill -9 -f "python -m script_producer" 2>/dev/null
pkill -INT -f "python -m stream_orchestrator" 2>/dev/null; sleep 2; pkill -9 -f "python -m stream_orchestrator" 2>/dev/null
```

---

## The user's working preferences — non-negotiable

Read [feedback_design_discipline.md](/Users/ularkimsanov/.claude/projects/-Users-ularkimsanov-Desktop-experiment-framework/memory/feedback_design_discipline.md) in full before doing anything. It has 5 patterns the user has reinforced across all of Module 1 + 2:

1. **Named abstractions in their own files** (e.g., `producer_queue.py`, not buried)
2. **Document escape hatches in design docs, do not pre-build them in code**
3. **Discrete state machines for multi-step confirmations** (queued → feeding → pending_seg_end → completed, NOT booleans)
4. **Alarm-grade operational signals with thresholds** (ERROR at 30s, not INFO on every event; expose state on `/healthz`)
5. **Live verification is the done-criterion, every time.** Tests passing, smoke checks green, design doc signed off — none of those close a phase. Live system behavior against an explicit criterion does.

**Special pattern this session has hammered home:**
- The user always says "stop and report" before claiming a phase is done. They will gate every transition.
- Never claim "Phase N done" — say "Phase N code is in; live verification [pending you / completed by me]" and be specific about which.
- Never blame canary or upstream issues without diagnostics first. The user shut down a "canary did it" framing this session — that was the wrong move.
- When the user pushes back, they're usually right. Look for the diagnosis you missed, don't restate your prior position.

**Other rules they've stated:**
- "Frozen except for bug fixes" — Module 1 is frozen. "Bug fix" qualifies for: corrects undesired observable behavior without changing architecture or adding functionality. The multi-sentence batch fix qualified; the speculative `lowLatencyMode: false` did not (it was a guess, not a diagnosed fix).
- Module 2 must talk to Module 1 only through `/producer/*` HTTP endpoints — never import from `stream_orchestrator`.
- Sonnet 4.6 for generation, Haiku 4.5 for validation (Phase 2). Skill-confirmed model IDs.
- 5-question (or N-question) sign-off pattern at every phase kickoff.

---

## Key files to know about

| File | What it does |
|---|---|
| [stream_orchestrator/ARCHITECTURE.md](stream_orchestrator/ARCHITECTURE.md) | Module 1 design (Phases 1-3) |
| [stream_orchestrator/PHASE_3_DESIGN.md](stream_orchestrator/PHASE_3_DESIGN.md) | Module 1 recovery design (Bug 1, 2, 3 history) |
| [script_producer/MODULE_2_ARCHITECTURE.md](script_producer/MODULE_2_ARCHITECTURE.md) | Module 2 design |
| [MODULE_1_BRIEF.md attached in conversation] | User's original Module 1 brief |
| [MODULE_2_BRIEF.md attached in conversation] | User's original Module 2 brief |
| `stream_orchestrator/stream_orchestrator/pacing.py` | Includes `_EMITTER_BATCH_TARGET_SEC=3.5`, `build_batch()` (just landed) |
| `stream_orchestrator/stream_orchestrator/feeder.py` | Uses `build_batch()` now (just landed) |
| `script_producer/script_producer/queue_feeder.py` | Uses `producer_queue_low_watermark_sentences` (queue-depth check; not runway) |

Tests:
- `stream_orchestrator/tests/test_pacing.py` — 43 tests, all green
- `stream_orchestrator/tests/test_producer_queue.py` — 18 tests, all green
- `stream_orchestrator/tests/test_supervisor_recovery.py` — 2 tests, all green
- `script_producer/tests/test_markers.py` — 16 tests, all green

---

## Things that have already been verified live (don't re-test)

From the first live run (before the batch fix):
- ✅ Module 1 + Module 2 both boot and run for 19+ minutes
- ✅ Module 2 fetches GitHub repos, generates scripts via Claude, queues them in SQLite
- ✅ Module 2 feeds scripts to Module 1 via `POST /producer/append`
- ✅ Module 1 splits scripts to sentences via `producer_queue.py`'s `ScriptIngestor`
- ✅ All 5 `phase_1_repos` covered (`tj/commander.js`, `sindresorhus/ky`, `vercel/next.js`, `denoland/deno`, `oven-sh/bun`)
- ✅ `supervisor.corpus_fallback_alarm` fires (organic + deliberate, both with matching `producer_queue_resumed`)
- ✅ Phase 3 SessionDeath recovery fires on real canary 503 (gap_sec ~12s)
- ✅ Module 2 `feeder.session_swap_observed` auto-adapts on M1 session swap
- ✅ `byte_drift = 0` across **373 / 373 appends**
- ✅ Markers fire (SEG_START / SEG_END / VIEW / HIGHLIGHT) — 67 events in JSONL
- ✅ Producer prompt cache marker present (will activate when SHOW_BIBLE crosses 2048-token floor in Phase 2)

**What's NOT verified yet (and is the next thing to do):**
- ❌ Inter-append gap p99 drops substantially from 15.6s after the batch fix
- ❌ User confirms by-ear the mid-word freezes are gone

---

## What you should do next, exactly

1. Read this handoff in full.
2. Read the two design discipline memories listed in §"User's working preferences."
3. Confirm to the user you're ready to drive the re-verification run; tell them to refresh their OBS Browser Source so it picks up wrapper.html (no behavioral changes there since their last open, but the observability overlay is in place at `?debug=1` if they want diagnostic info).
4. Start both daemons in background (the right cwd per §"Commands you'll need"). Capture stdout to `/tmp/m1.log` and `/tmp/m2.log`.
5. Wait for M1 streaming (`curl /healthz` polling until `status: streaming`).
6. Wait for first `feeder.append_ok` in M2 log.
7. Sample `/healthz` every 60s for ~10 minutes. Confirm `content_source: producer_queue` and `byte_drift: 0` throughout.
8. Force the corpus-fallback alarm test: kill M2, wait ~75-90s for alarm to fire, restart M2 (correct cwd!), confirm `producer_queue_resumed` event in M1 log.
9. After ~15 minutes total runtime, stop both daemons cleanly.
10. Compute the gap p99 against `/tmp/m1.log` (script in §"Commands you'll need"). **Compare to previous run's 15.6s.**
11. Ask user to confirm by-ear that mid-word freezes are gone or substantially less frequent.
12. Report:
    - Numeric scorecard (same shape as the previous report)
    - **The gap p99 delta vs 15.6s**
    - Phase 1 status: signed off (if both p99 drops AND user confirms by ear), OR flagged (if p99 doesn't drop substantially OR user still hears freezes — diagnosis was wrong, surface it)
13. **STOP. Do not start Phase 2.** Wait for user greenlight.

---

## Open small things

- Wrapper-page `?debug=1` overlay now exposes buffer/lastFrag/playback stall detection — added per user's diagnostic request, harmless if unused. Documented in [wrapper.html](stream_orchestrator/stream_orchestrator/wrapper.html).
- The `runway_push_threshold_sec` config field was renamed→removed because the queue-depth watermark is the correct backpressure signal. No backward compatibility shim — clean delete.
- Memory file [feedback_design_discipline.md](/Users/ularkimsanov/.claude/projects/-Users-ularkimsanov-Desktop-experiment-framework/memory/feedback_design_discipline.md) was updated this session to include Pattern 5 (live verification) — read it before claiming any phase done.
- A potential `Tier` selector framework is mentioned in `MODULE_2_ARCHITECTURE.md` for Phase 3; out of scope right now.

---

If you finish this verification and the user signs off Phase 1, they'll send a separate Phase 2 kickoff brief. **Do not start Phase 2 work proactively.**
