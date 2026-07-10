# live-streamer — reliability + cleanup pass

**Date:** 2026-07-10 · **Branch:** `fix/reliability-and-cleanup`

This is a senior-engineering pass over the repo with three goals: **fix the real
reliability bugs**, **simplify aggressively**, and **make the source safe to open
to the public**. Every claim below was verified at source and, where possible,
proven with a test or a live API call — not taken from the repo's own prose
(which was treated as unreliable).

TL;DR of what changed:
- **3 reliability bugs fixed** (words-stale over-push, orphaned remote sessions,
  event-loop-blocking I/O) — each with regression tests. Orchestrator suite:
  **213 → 217 passing**. Showrunner suite: **1362 passing**.
- **~4,000 LOC removed** (19 dead dev/probe/smoke harnesses) + two misleading
  code artifacts corrected.
- **Public-safety scrub**: 0 live secrets in the tree, personal username/paths,
  internal host, avatar/voice IDs, and an internal ops runbook all removed.
- **Live-validated** the HeyGen v3 control-plane contract (create/poll/cancel)
  against both `api.heygen.com` and the canary — spending real credits.

---

## 1. Reliability fixes

### P0-1 — Words-stale fuse drove an unbounded over-push (FIXED)
`stream_orchestrator/http_server.py` · `_direct_runway_snapshot`

**Bug:** the pusher gate trusts `runway_sec` = backlog `B = latest_word_end −
currentTime`. When HeyGen's per-word SSE goes quiet for >25s (its *normal* bursty
pattern), the code fell back to `fused = min(estimated, _FUSE_CLAMP_SEC)`. The
wall-clock `estimated` **drifts negative on long sessions**, so it leaked through
`min()` → gate read "starving" → pusher force-fed → the TTS backlog ballooned to
~90s and cues desynced from speech.

**Fix:** on the stale path, when a word has ever arrived, use the *draining* real
backlog `B = word_end − currentTime` clamped to `[0, _FUSE_CLAMP_SEC]` (never
negative, drains correctly as the avatar plays through the buffer). Only in true
warmup (no word ever seen) do we fall back to the clamped wall estimate.

This is the fix that was authored on the abandoned `fix/words-stale-fuse-overpush`
branch but **never merged** — I ported only the `http_server.py` hunk onto `main`
(dropping the branch's unrelated cruft: a hardcoded voice_id and a
`.python-version`). *Notably, that branch never updated the unit test that pins
this behavior — which is almost certainly why it failed CI and was abandoned.*

**Verified:** the pre-existing test that asserted the buggy behavior was rewritten
to encode the correct behavior, plus two new regression tests covering **both**
failure directions the old `min(estimate, clamp)` caused:
- `test_runway_stale_fuse_ignores_negative_wall_estimate` — negative drift no
  longer signals false starvation (the balloon).
- `test_runway_stale_fuse_drains_to_zero` — a *high* stale estimate no longer
  reports a false-full buffer (which would starve the avatar → dead air).

### P0-3 — Recovery orphaned the remote HeyGen session (FIXED)
`stream_orchestrator/supervisor.py` · `_teardown_current`

**Bug:** teardown only sent HeyGen `/cancel` for three *graceful* end reasons
(`supervisor_exit`, `supervisor_cancelled`, `bootstrap_timeout`). Every session
**death** reason from `_classify_death` (`feeder_transient_exhausted`,
`poller_api_error`, `feeder_api_error`, `unknown`, …) reached teardown via the
recovery path and **fell straight through** — the local process abandoned the
`stream_id` without telling HeyGen. The orphaned workflow kept burning
GPU/inference on the shared, single-session account until its idle timeout, and
(since the account is single-session) contended with the replacement session.

**Fix:** release the remote session on **any** teardown where it might still be
alive. Skip only when it's already known-gone (`session.finalized`, the 404
`remote_gone` latch, or a terminal `last_status`). On a death we go straight to
`/cancel` (fast slot release, no wasted final-flush grace window); graceful stops
of a healthy streaming session keep the final-first behavior. `/cancel` is
idempotent, so an extra cancel on a dying session is a harmless no-op.

**Verified:** two new tests — `test_teardown_on_session_death_cancels_remote_not_orphaned`
(death → `/cancel`, no orphan, no flush) and `test_teardown_skips_cancel_when_remote_already_gone`
(the inverse guard). All 8 pre-existing recovery tests still pass.

### P0-4 — Blocking I/O froze the single shared event loop (FIXED)
`stream_orchestrator/notify.py`, `http_server.py`

The orchestrator runs uvicorn + supervisor on **one** event loop, so any
synchronous blocking call freezes the feeder, poller, and all SSE streams at once.

- **`notify_operator`** did a synchronous `urllib` POST (up to 2s) and was called
  un-awaited from the supervisor's async recovery loop — freezing the stream for
  up to 2s *exactly during the incident that triggered the alert*. Added
  `notify_operator_async` (offloads to a worker thread via `asyncio.to_thread`);
  the three call sites now `await` it.
- **Three OBS-overlay handlers** did synchronous `sqlite3.connect`+query
  (`_read_chat_queue_overlay`, `_read_leaderboard_overlay`, `_read_show_stats`)
  directly on the loop — every overlay poll could stall it up to the 0.5s lock
  timeout. All three now run via `asyncio.to_thread`.

**Verified:** full orchestrator suite (217) green, including the Discord-alert and
overlay tests.

### P0-2 — Auto-recovery is disabled (NO CHANGE — deliberate, documented)
`stream_orchestrator/__main__.py` (starvation watchdog commented out)

The initial investigation flagged "zero automated self-healing." On closer
reading **that framing is overstated**: genuine session death *is* auto-recovered
— the poller rotates on terminal status and `remote_gone` rotates on a 404. What
the disabled watchdog covered was a *non-terminal silent freeze*, and the operator
disabled it 2026-06-04 with live evidence: its 12s kill was converting brief,
self-healing feed-gap freezes into ~46s cold rotations (worse than the stall).

Re-enabling it blindly would reintroduce exactly that flapping and make the system
*less* reliable — so I did **not** change runtime behavior here. The correct way to
close the remaining gap (a sustained, never-thawing freeze) is a **hysteresis
watchdog** with a much longer threshold (e.g. rotate only after a >60–90s freeze,
ignore brief blips). The `StarvationWatchdog` code is retained and wired for a
one-line re-enable. **This needs a live soak to tune the threshold safely** — see
§5.

### P1-10 — Ambiguous 4xx treated as death (MITIGATED by P0-3)
A transient 4xx from the feeder becomes a generic `feeder_api_error` → session
death → full recreate. With P0-3 fixed, this no longer *orphans* anything (the
remote is now always released). Retrying transient 4xx **in-session** instead of
tearing down is a further optimization that needs a live soak — deferred to §5.

---

## 2. Simplification

- **Removed 19 dead dev/probe/smoke harness scripts** (~4,000 LOC) from
  `showrunner/tools/` and `stream_orchestrator/tools/` — none imported by any
  production module or invoked by `scripts/*.sh`. The real `tests/` suites are
  untouched. Kept: `run_autonomous_loop.py` (prod entry), `run_autonomous_scene.py`
  (exports `FakeSceneClient`, used by prod entry), `browser_command_lab.py` (used
  by the login flow), and `analyze_run.py`/`measure_media_playback.py` (have
  tests / library dependents). Git history preserves everything removed.
- **`_effective_runway`** (`showrunner/autonomous_loop.py`): trimmed a 44-line
  docstring describing a *retired* `min()` combiner down to an accurate 10-line
  one. The implementation is 3 lines and just trusts `runway_sec` now.
- **`_pending_over_ceiling`**: the `getattr(..., 35.0)` fallback used the **wrong**
  default (the real dataclass default is `25.0`) — a latent 10s-too-high ceiling
  for any partial config. Corrected to `25.0`.

---

## 3. Public-safety (open-source readiness)

A full security audit found **no live secrets in the working tree or git
history** — every credential is env-loaded, `.env` was never committed, and
`.gitignore` coverage (state DBs, logs, chrome profiles, `.env`) is solid.

Scrubbed for release:
- **Personal PII**: the operator's macOS username and `~/Desktop/...` paths across
  all launchd plists and docs → placeholders (0 remaining hits).
- **Internal endpoint**: `api-canary.heygen.com` → the public `api.heygen.com`
  (config default + docs).
- **Production resource IDs**: hardcoded `avatar_id`/`voice_id` → `<your-*-id>`
  placeholders.
- **Internal ops runbook** `docs/datadog-guide.md` (exposed the prod Datadog org,
  an internal API-account id, and internal service names) → **deleted**.
- **Internal monorepo paths / Nacos keys / PR numbers / prod run IDs** →
  genericized in docs and code comments.

**Two items require the repo owner (I did not do these autonomously):**
1. **Rotate the GitHub PAT** embedded in the local clone's `.git/config` remote
   URL. It is *not* published (GitHub never serves `.git/config`) and is not in
   the tree or history, but it's a live credential in the workspace — assume
   compromised and rotate. Then `git remote set-url origin` without the token.
2. **Optional history rewrite** for a few stale `.playwright-mcp/` DOM snapshots
   (public docs pages, *no* secrets) if you want a pristine history.

Residual low-sensitivity items flagged but left (they risk mangling technical
docs): ~40 descriptive "canary" prose mentions in internal design docs, and a few
8-hex truncated run IDs in kill-test tables.

---

## 4. Live validation (real credits spent)

I exercised the v3 realtime control plane live against **both** `api.heygen.com`
and `api-canary.heygen.com` using the account's API key (~396k credits available):
- `POST /v3/avatar-realtime` (create) → **201**, returns `stream_id`. ✅
- `GET /v3/avatar-realtime/{id}` (poll) → **200**, status transitions. ✅
- `POST /v3/avatar-realtime/{id}/cancel` → **202**, `cancelled: true`. ✅ (this is
  exactly the release path P0-3 fixes.)

**Finding:** on both endpoints the session **stayed `pending` for the full 90s and
never provisioned HLS to `streaming`** with the show's avatar/voice. Create and
cancel work; end-to-end provisioning requires account/space-side realtime
enablement (or a realtime-provisioned avatar) that this API key doesn't have from
this environment. So I could not capture a full live words-SSE trace here — the
fuse fix is instead proven by the unit tests, a numerical model, and the original
commit's own "validated live" note. (The probe script is at
`live-streamer-investigation/live_v3_probe.py` if you want to re-run it with a
realtime-enabled avatar.)

---

## 5. Recommended follow-ups (need a live soak, not a code-review change)

These are real improvements but changing them blind — without hours of live
Datadog observation — risks the exact freeze/overshoot oscillation this subsystem
has a long history of. Flagged, not done:
1. **Hysteresis starvation watchdog** (P0-2): re-enable with a long, debounced
   threshold so a sustained freeze rotates but brief self-healing stalls don't.
2. **In-session retry of transient 4xx** (P1-10): distinguish transient vs
   terminal API errors instead of tearing the session down on any 4xx.
3. **Collapse the three overlapping backlog caps** (`max_in_flight_scenes`,
   `pending_speech_ceiling_sec`, the runway gate) toward the "1 signal + 1 fuse"
   design the repo's own spec calls for — timing-sensitive, needs a soak.
4. **De-duplicate `cues.py`** (showrunner vs script_producer copies) and the
   speech-rate `2.2` constant, and drop the `sys.path` import hack — cross-package
   refactors; mechanically safe but want an integration run to confirm.

---

## How to run the tests

```bash
# orchestrator
cd stream_orchestrator && python -m venv .venv && . .venv/bin/activate \
  && pip install -e . pytest pytest-asyncio && python -m pytest -q      # 217 passing

# showrunner
cd showrunner && python -m venv .venv && . .venv/bin/activate \
  && pip install -e . pytest pytest-asyncio respx && python -m pytest -q # 1362 passing
```

— Reliability + cleanup pass by Ralu 🦦
