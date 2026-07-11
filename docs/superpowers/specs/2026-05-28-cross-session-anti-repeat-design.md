# Cross-Session Anti-Repeat — Design Spec (Plan 8)

**Date:** 2026-05-28
**Status:** Design — awaiting implementation plan
**Predecessors:**
  - [2026-05-27-episode-v2-design-and-plan.md](2026-05-27-episode-v2-design-and-plan.md) — Plan 6 (`ShowLedger` in-process memory) + Plan 7 (`VerdictStore` durable rows)
  - [2026-05-28-episode-transition-and-discovery-design.md](2026-05-28-episode-transition-and-discovery-design.md) — `ShowLedger.recent_slugs()` is the duplicate filter for trending picks
**Scope:** Make the anti-repeat memory survive a process restart so the show doesn't re-roast yesterday's repos at 6:05 AM after a 6 AM bounce.

---

## Problem

`ShowLedger` is an in-process deque (max 6 entries) that the next episode author reads as anti-repeat memory. It works correctly within a single show session. The moment the showrunner process restarts — operator bounce, OOM, scheduled redeploy — the deque empties.

Concrete symptom:

- Session A (Mon 6 PM): roasts `react`, `bun`, `ruff`, `MoneyPrinterTurbo`, `twentyhq/twenty`.
- Operator bounces the process at midnight.
- Session B (Tue 12:05 AM): chat queue is empty, `--autonomous-trending-on-empty` is on, trending preflight runs, picks rank-1 from `github.com/trending`. Today's rank-1 is still `MoneyPrinterTurbo`. The ledger is empty so duplicate-filter doesn't fire. The avatar re-roasts MoneyPrinterTurbo with no memory of the prior verdict — score drift is even possible (LLM might say 38 today, 44 tomorrow).
- The audience watches the same repo run, same critique angle, no callback. The show feels like a goldfish.

The data to fix this **already exists**. Plan 7's `VerdictStore` writes every episode verdict (repo, score, verdict_line, submitter, ruled_at) to `state/verdicts.sqlite`. The leaderboard overlay already reads it. We just don't hydrate `ShowLedger` from it on boot.

---

## Non-goals (explicit deferrals)

- **Multi-day staleness windowing.** v1 hydrates the most recent N verdicts regardless of how old they are. A repo roasted last Tuesday counts the same as one roasted 30 minutes ago for duplicate-filter purposes. Acceptable: the show airs ~50 episodes/day, so the 6-entry window is naturally a recency cap.
- **Sharing the ledger across concurrent showrunner instances.** v1 assumes one writer process. Two showrunners pointed at the same `verdicts.sqlite` would each hydrate cleanly on boot but their in-process ledgers would drift during runtime. Not a current scenario.
- **Renaming `ShowLedger` to `EpisodeMemory` or similar.** The name is fine; the surface area stays compatible.
- **Editing the existing `verdicts.sqlite` schema.** The reader's `repo_scores` columns are pinned by the leaderboard contract. We read existing fields only.
- **A separate "do not roast again ever" table.** A blocklist is a future feature; ShowLedger's bounded window is the right shape for "freshness rotation."

---

## Architecture

One method added to `VerdictStore` (read-side), one method added to `ShowLedger` (hydrate), one call site in `tools/run_autonomous_loop.py` between `VerdictStore.open()` and `AutonomousLoop(...)`.

```
process boot
   │
   ▼
VerdictStore(path).open()                       (existing)
   │
   ▼
recent = VerdictStore.recent_summaries(n=6)     (NEW — read-only)
   │
   ▼
ShowLedger().hydrate(recent)                    (NEW — bulk-append, newest-first)
   │
   ▼
AutonomousLoop(..., show_ledger=hydrated)       (existing — takes the prebuilt ledger)
   │
   ▼
First _select_next_episode_source() call
already sees a populated recent_slugs(), so the
trending duplicate-filter Just Works.
```

Persist path stays unchanged: every verdict-scene serve still calls `_persist_episode_verdict` → `VerdictStore.record`. New verdicts append to the same SQLite the next boot will hydrate from.

---

## Components & interfaces

### Modified: `showrunner/showrunner/verdict_store.py`

Add ONE method (read-only, no schema change):

```python
def recent_summaries(self, *, n: int = 6) -> list[EpisodeSummary]:
    """Return the N most-recent verdicts as EpisodeSummary objects,
    newest first.

    Reads MAX(id) per repo so a re-roast supersedes the older row
    (matches the leaderboard reader's `_read_leaderboard_overlay`
    semantics; the ShowLedger's anti-repeat key is the repo, not the
    individual roast). Best-effort: any SQLite error returns an empty
    list and logs at WARNING — the show MUST boot even if the DB is
    corrupt.

    `EpisodeSummary.beats` is left empty (we don't persist beats);
    `submitter` is read from the row. That's all the author memory
    block needs for anti-repeat — beat detail is only useful for
    same-session anti-repeat (prior scenes in this run still record
    full beats via the runtime path)."""
```

Implementation note: query is identical in shape to `_read_leaderboard_overlay`'s top-N, ordered by `id DESC` (insertion order ≈ chronological). Returns up to `n` rows, each mapped to `EpisodeSummary(repo, score, verdict_line, beats=(), submitter)`.

### Modified: `showrunner/showrunner/show_ledger.py`

Add ONE method:

```python
def hydrate(self, summaries: Iterable[EpisodeSummary]) -> int:
    """Pre-populate the ledger from a durable store (Plan 8 boot path).

    Idempotent: clears the existing deque first so re-calling on the
    same instance doesn't double-stack. Newest-first input is preserved
    (the deque keeps newest at the LEFT, same as record()).

    Returns the number of summaries actually loaded (capped at
    `max_history`). Out-of-budget summaries silently drop.

    No-op when the input is empty — the ledger stays in its default
    (empty) state, which matches the pre-Plan-8 behavior exactly."""
```

The existing `record()` semantics stay unchanged. Runtime `record()` calls during the session still append at the front; the hydrated entries naturally roll off the right edge as new episodes air.

### Modified: `showrunner/tools/run_autonomous_loop.py`

Right after `VerdictStore.open()`, before `AutonomousLoop(...)` is built:

```python
# Plan 8: cross-session anti-repeat. Read up to ShowLedger.max_history
# recent verdicts and hydrate the in-process ledger so a process bounce
# doesn't reset the anti-repeat window. Best-effort: a DB read failure
# logs and the loop starts with an empty ledger (pre-Plan-8 behavior).
hydrated_count = 0
if verdict_store is not None:
    try:
        recent = verdict_store.recent_summaries(n=ShowLedger.max_history)
        hydrated_ledger = ShowLedger()
        hydrated_count = hydrated_ledger.hydrate(recent)
    except Exception as e:  # noqa: BLE001 - boot must succeed
        logger.warning("show_ledger.hydrate_failed error=%s", str(e)[:160])
        hydrated_ledger = ShowLedger()
else:
    hydrated_ledger = ShowLedger()

logger.info(
    "show_ledger.hydrated count=%s max_history=%s",
    hydrated_count, hydrated_ledger.max_history,
)
```

And the `AutonomousLoop(...)` construction gains one explicit kwarg:

```python
loop = AutonomousLoop(
    ...,
    show_ledger=hydrated_ledger,   # NEW
)
```

### Modified: `showrunner/showrunner/autonomous_loop.py`

`AutonomousLoop.__init__` gains one optional kwarg `show_ledger: ShowLedger | None = None`. When supplied, replaces the default `self._show_ledger = ShowLedger()`. When `None`, the existing behavior is byte-for-byte preserved. Effectively a hook: tests already construct loops with `loop._show_ledger = ShowLedger()` post-init via the `__new__` fixtures; this just makes the production path explicit.

---

## Data flow

### Boot

```
state/verdicts.sqlite
   ↓ recent_summaries(n=6)
[EpisodeSummary(twentyhq/twenty, 52, "…", submitter=None),
 EpisodeSummary(MoneyPrinterTurbo, 38, "…", submitter=None),
 EpisodeSummary(ruff, 82, "…", submitter=None),
 EpisodeSummary(hardikpandya/stop-slop, 22, "…", submitter=None),
 EpisodeSummary(Lum1104/Understand-Anything, 47, "…", submitter=None),
 EpisodeSummary(DigitalPlatDev/FreeDomain, 28, "…", submitter=None)]
   ↓ ShowLedger.hydrate(...)
ShowLedger._history (deque, max=6, newest left)
   ↓ ShowLedger.recent_slugs()
frozenset({twentyhq/twenty, MoneyPrinterTurbo, ruff, ...})
   ↓ trending preflight
filtered_trending_map = trending_map.filter_against(recent_slugs)
   → 6 repos already on the list get dropped; trending picks rank-1 of
     what's left.
```

### Runtime (unchanged)

When the show airs an episode and the verdict scene serves, `_persist_episode_verdict` writes to `VerdictStore` AND `_show_ledger.record(...)` appends to the in-process deque. No change. The next boot reads the row we just wrote.

### Cut-short episodes

URL divergence drops the verdict-scene before it can serve → no `_persist_episode_verdict` call → no row written. Same lifecycle as Plan 7. Cross-session anti-repeat correctly skips cut-short episodes (we don't want to remember an episode the audience never finished hearing).

---

## State on `VerdictStore`

No new mutable state. The new `recent_summaries(n)` is a read-only query against the existing `repo_scores` table. No schema change.

## State on `ShowLedger`

No new fields. The new `hydrate(iterable)` is a bulk variant of `record()`. The bounded deque (`max_history=6` by default) does the natural cap.

## State on `AutonomousLoop`

`show_ledger: ShowLedger` is already a field. The new constructor kwarg lets the runner inject a pre-hydrated instance instead of constructing a fresh empty one.

---

## Error handling, degradation, telemetry

| Failure | Severity | Recovery |
|---|---|---|
| `verdicts.sqlite` doesn't exist | Recoverable | `VerdictStore.open()` creates it; `recent_summaries(n=6)` returns `[]`; ledger starts empty (pre-Plan-8 behavior) |
| `verdicts.sqlite` is corrupted | Recoverable | `recent_summaries` catches `sqlite3.Error`, logs `verdict_store.recent_summaries_failed`, returns `[]` |
| Schema missing the `repo_scores` table | Recoverable | Same as above — empty list, log, continue |
| Row with NULL or out-of-range `score` | Recoverable | Skip the row (or clamp to 0-100); never fail the whole hydrate |
| `recent_summaries(n)` raises any other exception | Recoverable | Caught at the runner-level `try/except`; ledger starts empty |

### Telemetry — new log events

| Event | Level | Fields |
|---|---|---|
| `show_ledger.hydrated` | INFO | `count`, `max_history` |
| `show_ledger.hydrate_failed` | WARNING | `error` (truncated) |
| `verdict_store.recent_summaries_failed` | WARNING | `error` (truncated) |

All three pipe through the existing `logger` channel — no new sinks.

### Reactive runtime: unaffected

`ShowLedger` is only touched by episode mode. Reactive runs construct the runner with `episode_producer=None`, which already skips the VerdictStore construction. Reactive's behavior is byte-for-byte unchanged.

---

## Testing strategy

Baseline before this work: 882 passing. Target: +12 new tests, zero regressions.

### New test cases

| File | Coverage |
|---|---|
| `showrunner/tests/test_verdict_store.py` | `recent_summaries` returns rows newest-first / honors n cap / returns [] on missing DB / returns [] on corrupted DB / MAX(id) per repo (re-roast supersedes) / submitter passes through |
| `showrunner/tests/test_show_ledger.py` | `hydrate([])` no-op / `hydrate([s1, s2, s3])` populates in order / `hydrate(...)` is idempotent (clears + reloads) / hydrate respects `max_history` cap / hydrate then record stacks normally / recent_slugs reflects hydrated entries |
| `showrunner/tests/test_run_autonomous_loop_layout.py` | New: the boot wiring constructs `ShowLedger`, calls `hydrate`, passes to `AutonomousLoop` (use fakes for VerdictStore + AutonomousLoop construction) |

### Critical contracts

1. **Hydrate is idempotent.** Calling twice produces the same final state. The implementation must clear the deque first (or assert empty).
2. **Hydrate preserves newest-first.** The order in the input list matches the order of `recent()` after hydrate.
3. **Hydrate caps at `max_history`.** Passing 10 summaries to a `max_history=6` ledger keeps the first 6.
4. **A DB read failure never breaks boot.** Test forces `sqlite3.Error`; runner still constructs AutonomousLoop.
5. **Reactive mode is byte-for-byte unchanged.** No VerdictStore construction in reactive runs; ledger stays empty; existing tests pass without modification.

### Live test (opt-in)

| Test | What it does | Cost |
|---|---|---|
| `tests/live/test_cross_session_anti_repeat_live.py` | Construct a real `VerdictStore` against a `tmp_path` DB, record 3 fake verdicts, close, re-open as fresh store, hydrate ShowLedger, assert the 3 slugs are in `recent_slugs()` | ~10ms |

### Manual smoke

After unit tests pass:

```bash
# 1. Make sure verdicts.sqlite has rows
sqlite3 state/verdicts.sqlite "SELECT count(*) FROM repo_scores"

# 2. Restart the show
scripts/03-run-autonomous-show.sh --episode-mode

# 3. Watch boot log for:
#    show_ledger.hydrated count=N max_history=6
#    (where N matches the row count from step 1, capped at 6)

# 4. Force a trending compile to verify recent_slugs filter is active:
#    Wait for the first trending preflight; watch for
#    episode.trending_preflight_done total_entries=16 filtered_entries=<N>
#    where <N> < 16 if any hydrated slugs are on trending today
```

---

## Files summary

**New:** none (all changes are method additions to existing modules)

**Modified:**
- `showrunner/showrunner/verdict_store.py` — add `recent_summaries(*, n)`
- `showrunner/showrunner/show_ledger.py` — add `hydrate(summaries)`
- `showrunner/showrunner/autonomous_loop.py` — `__init__` gains `show_ledger=None` kwarg, replaces default when supplied
- `showrunner/tools/run_autonomous_loop.py` — boot-path hydrate block + pass into `AutonomousLoop`
- `showrunner/tests/test_verdict_store.py` — recent_summaries tests
- `showrunner/tests/test_show_ledger.py` — hydrate tests
- `showrunner/tests/test_run_autonomous_loop_layout.py` — boot-wiring test

**Unchanged contracts (explicit):**
- `verdicts.sqlite` schema (Plan 7)
- `ShowLedger.record` / `recent` / `recent_slugs` / `render` (Plan 6)
- Reactive runtime (default OFF for episode mode, default-construct empty ledger)
- Trending preflight + filter semantics (consumes `recent_slugs` — works the same, just with more entries on boot)

---

## Open follow-ups (NOT in v1 scope)

- **Per-day windowing.** Right now a repo from 30 days ago counts the same as one from 30 minutes ago. If the show ever airs hundreds of episodes per day, the natural 6-entry deque does the windowing implicitly — but for low-volume shows a "last 7 days" filter might add freshness.
- **Score-history surface.** With cross-session memory, the show could narrate "we gave this a 38 last Tuesday — has anything changed?" That's a re-roast callback feature, future plan.
- **Submitter affinity.** If `@kev` dropped 5 repos and 4 scored under 30, the show could side-eye their next submission. Requires submitter-history aggregation, future plan.
