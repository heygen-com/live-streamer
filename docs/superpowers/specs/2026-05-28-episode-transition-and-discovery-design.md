# Episode Transition & Autonomous Discovery — Design Spec

**Date:** 2026-05-28
**Status:** Design — awaiting implementation plan
**Predecessors:** [2026-05-27-episode-v2-design-and-plan.md](2026-05-27-episode-v2-design-and-plan.md) (episode v2 foundations, Plans 1–6)
**Scope:** §7 (episode transitions) + §8 (autonomous discovery) from the 2026-05-28 live-LLM review

---

## Problem

After Plan 6 (cross-episode memory via `ShowLedger`), the live-streamer can compile one episode and carry its summary into the next author call — *if* a next source exists. Today:

- `_select_next_episode_source` returns `None` once the chat queue is empty and the seed URL has been used. The loop falls back to reactive on the same page indefinitely.
- `_compile_next_episode` is called *lazily* from `_next_episode_scene` only after the scene deque drains. That leaves a ~12–15s gap of dead air or reactive filler between episodes.
- The only transition vocabulary is one pre-baked `_build_chat_ack_scene` per chat row. There is no autonomous discovery, no Google-search theater, no callback handling for duplicates, no link curiosity, and no awareness of trending repos.
- Plan 6's `ShowLedger.recent()` exists but is only consulted as anti-repeat *memory* for the next author call. It is not used to *filter* which repo we roast next.

This spec closes those gaps. v1 ships a complete cross-episode loop closure: compile-ahead, four transition kinds (one autonomous), trending-page parsing with reviewed-repo filtering, and link curiosity via httpx pre-fetch + visible click.

---

## Non-goals (explicit deferrals)

- **`verdict_store.sqlite` durable cross-session memory** — Plan 7. v1 relies on the in-process `ShowLedger` (max ~6 entries). A process restart "forgets" what was roasted. Acceptable for now; the autonomous-skip filter still works within a single show session.
- **`hunt_scroll` / `skim_scroll` cue ops** — surfaced in the older §4 review, orthogonal to transitions.
- **Per-card trending narration** (commenting on multiple cards while scrolling) — v1 ships a 2-scene browse-then-pick; richer trending segments are future work.
- **20+ episode long-soak automated test** — manual smoke only in v1.

---

## Design choices (recap of brainstorming)

| Question | Decision |
|---|---|
| When is episode N "done" → compile N+1? | `runway_sec < 45 AND _episode_scenes empty AND _episode_stream_complete=True` — fired from `_pusher_worker` after each push. |
| Next source when chat empty? | Visible trending browse on `github.com/trending`. |
| How does the LLM "see" trending? | Structured `TrendingMap` (mirrors `RepoMap.anchors`) + visual-narration cue framework. |
| Link curiosity inside a README? | httpx pre-fetch attached to outline links + LLM-emitted `visit_link` cue_intent → deterministic visible click + back. |
| Reviewed-repo duplicate handling? | Autonomous picker skips entries in `ShowLedger.recent()`. Chat submissions for duplicates get a collapsed callback acknowledgement scene; the actual episode is the next non-duplicate source. |
| Google search role? | Default transition for all chat episodes (Twitch UX). |
| Transition authoring approach? | Mini-episode author per transition kind — one LLM call per transition type, each with its own prompt template that inherits `SHOW_VOICE`. |

---

## Architecture

Three subsystems with one load-bearing decision each.

### 1. Compile-ahead scheduler — *when*

A new `_maybe_kick_compile_ahead()` method called from `_pusher_worker` after each successful push. Fires when ALL hold:

- `self._episode_stream_complete is True` (no in-flight task)
- `len(self._episode_scenes) == 0` (deque drained)
- `runway_sec < 45.0` (HeyGen buffer about to draw down)

`asyncio.create_task(_compile_next_episode_streaming())` — fire-and-forget. Idempotent via the existing in-flight guard at [autonomous_loop.py:1265](../../showrunner/showrunner/autonomous_loop.py#L1265). The existing lazy call at [autonomous_loop.py:1598](../../showrunner/showrunner/autonomous_loop.py#L1598) stays as a safety net.

### 2. Source selection — *what*

`_select_next_episode_source()` returns one of three primary kinds (DIRECT_ACK, GOOGLE_ACK, TRENDING_BROWSE). CALLBACK is **not** a primary kind — it's a *modifier* that prepends a collapsed acknowledgement scene to whichever primary branch runs.

The selector runs in two phases:

```
Phase A (chat-walk; mutates nothing, builds callback list):
  while head = chat_queue.peek_at(offset):
    ├─ head.ack_source == "template_bad_url"
    │     → STOP. Return DIRECT_ACK(bad_url=True, chat_request_id=head.id).
    │       (Bad URLs never get callback prefix — apology stands alone.)
    ├─ head.repo_slug ∈ ShowLedger.recent_slugs
    │     → append head.id+submitter to callback list, advance offset
    └─ fresh row
        → STOP. primary = GOOGLE_ACK(url=head.github_url,
                                     chat_request_id=head.id,
                                     submitter=head.twitch_user).
                                     Break from loop.

Phase B (assemble final source):
  if no primary set in Phase A:
    ├─ !episode_seeded AND episode_seed_url set
    │     → primary = DIRECT_ACK(url=seed_url, submitter=None)
    ├─ _autonomous_trending_on_empty AND seeded
    │     → primary = TRENDING_BROWSE
    └─ else → return None (reactive fallback)

  if callback list non-empty AND primary is not None:
    → build ONE collapsed CALLBACK scene naming up to 3 submitters
    → primary.transition_scenes = (callback_scene, *primary.transition_scenes)
    → primary.collapsed_chat_request_ids = tuple(ids from callback list)

  return primary
```

Phase A only peeks (no mark_skipped). Phase B's `mark_skipped(reason="callback")` is invoked during compile success — see Data Flow.

### 3. Transition layer — *how*

Four mini-episode authors in a new module `episode_transitions.py`, one async function per `TransitionKind`. Each is a one-shot LLM call (not streamed) returning 1–2 `Scene` objects with page-changing cue_intents. All prompts inherit `SHOW_VOICE` so transition narration matches roast narration.

| Kind | Role | When | Scenes | Page-changing cue |
|---|---|---|---|---|
| `DIRECT_ACK` | Primary | Bad URL apology / seed bootstrap | 1 | `navigate` (or none for bad URL) |
| `GOOGLE_ACK` | Primary | Default chat transition | 1 | `new_tab` → `google_search` → `click` first github result by href prefix |
| `TRENDING_BROWSE` | Primary | Autonomous (no chat, no seed) | 2 | Scene 1: `navigate` to /trending. Scene 2: `click` chosen entry's `css=a[href$=…]` selector |
| `CALLBACK` | Modifier (prepend) | One or more chat rows duplicate `ShowLedger.recent()` | 1 | None — page-changing cue belongs to the primary scene that follows |

`TRENDING_BROWSE` is the only primary kind that emits TWO scenes because it must observe the trending page before picking. The trending capture happens via the hidden executor (preflight) during the *prior* episode's audio, so by compile-ahead time the `TrendingMap` is already cached.

`CALLBACK` is never returned as a primary kind — `author_transition(CALLBACK, ...)` is invoked from Phase B of the selector to produce the prepended acknowledgement scene. The primary kind (GOOGLE_ACK / DIRECT_ACK / TRENDING_BROWSE) still runs after.

---

## Components & interfaces

### New module: `showrunner/showrunner/trending_map.py`

```python
@dataclass(frozen=True)
class TrendingEntry:
    repo_slug: str          # "owner/name" — anti-dup key vs ShowLedger
    repo_url: str           # absolute https URL the click lands on
    headline_text: str      # visible card text
    description: str        # short repo description from the card
    selector: str           # css=a[href$="/owner/name"] — Playwright-stable
    rank: int               # 1-25, position on the trending page
    language: str | None    # "Python", etc.

@dataclass(frozen=True)
class TrendingMap:
    entries: tuple[TrendingEntry, ...]
    period: str  # "today" | "weekly" | "monthly"

    def filter_against(self, ledger_slugs: frozenset[str]) -> TrendingMap:
        """Drop entries whose repo_slug appears in the ledger."""
```

### New module: `showrunner/showrunner/episode_transitions.py`

```python
class TransitionKind(str, Enum):
    DIRECT_ACK = "direct_ack"
    GOOGLE_ACK = "google_ack"
    CALLBACK = "callback"
    TRENDING_BROWSE = "trending_browse"

@dataclass(frozen=True)
class TransitionContext:
    kind: TransitionKind
    submitter: str | None
    target_repo_slug: str | None
    target_repo_url: str | None
    prior_summary: EpisodeSummary | None   # CALLBACK only
    collapsed_submitters: tuple[str, ...]  # CALLBACK only, ≤3 entries
    trending_map: TrendingMap | None        # TRENDING_BROWSE only
    memory: str                             # ShowLedger.render()

async def author_transition(client, ctx: TransitionContext) -> tuple[Scene, ...]:
    """Dispatches by ctx.kind to one of four private prompt builders.
    Returns 1-2 Scenes with page-changing cue_intents.
    Falls back to a deterministic template on any author/parse failure."""
```

Each kind has its own ~30-line system prompt. User payloads are small JSON. All four inherit `SHOW_VOICE` from `show_voice.py`.

### New module: `showrunner/showrunner/link_peek.py`

```python
@dataclass(frozen=True)
class LinkPeek:
    title: str
    summary: str       # cleaned, ≤400 chars
    final_url: str     # after redirects

async def peek_link(
    url: str,
    *,
    timeout_sec: float = 1.0,
    max_bytes: int = 30_000,
) -> LinkPeek | None:
    """httpx fetch with size + time cap. Returns None on timeout, non-200,
    non-HTML content-type, or any exception. Always logs entry + exit."""
```

### New cue intent kind: `visit_link`

`episode_author.CUE_INTENT_KINDS` extends to `{"quote", "item", "link", "section", "visit_link"}`. Payload extends `cue_intents[i]` with optional `visit_link_url`. When `kind="visit_link"`, the grounder emits a deterministic 2-cue pair:

- Scene N: `click` (or `new_tab` for off-host links) on the link's stable selector + a short `wander` for narration on destination
- Scene N+1: `back` (or `close_tab`) prepended, anchored to the opening word so the avatar lands back on the repo before scene N+1's first authored cue fires

If `visit_link` is on the last scene of an episode, the grounder appends the `back` cue to the SAME scene, anchored late. `mailto:` and `javascript:` URLs are rejected at grounding time.

### Evolved type: `_EpisodeSource`

```python
@dataclass(frozen=True)
class _EpisodeSource:
    transition: TransitionKind                       # NEW — required
    url: str                                         # NOW OPTIONAL — empty for TRENDING_BROWSE pre-pick
    submitter: str | None
    chat_request_id: int | None
    nav_scene: ScenePlannerResult | None             # legacy field, used by one-shot path
    transition_scenes: tuple[Scene, ...] = ()        # NEW — 1-2 mini-episode scenes
    prior_summary: EpisodeSummary | None = None      # NEW — CALLBACK only
    collapsed_chat_request_ids: tuple[int, ...] = () # NEW — rows to mark_skipped on success
    bad_url: bool = False
```

### Modifications to existing modules

| File | Change |
|---|---|
| [autonomous_loop.py](../../showrunner/showrunner/autonomous_loop.py) `__init__` | New fields: `_pending_trending_map`, `_trending_preflight_task`, `_callback_enabled`, `_autonomous_trending_on_empty` |
| [autonomous_loop.py](../../showrunner/showrunner/autonomous_loop.py) `_pusher_worker` | Call `_maybe_kick_compile_ahead()` after each push |
| [autonomous_loop.py](../../showrunner/showrunner/autonomous_loop.py) `_select_next_episode_source` | 2 branches → 4 with callback-collapse pre-pass |
| [autonomous_loop.py](../../showrunner/showrunner/autonomous_loop.py) `_compile_next_episode_streaming` | Read `source.transition_scenes`; for TRENDING_BROWSE, run two-step (preflight already done → author both scenes → push → roast streams after click lands) |
| [browser_scout.py](../../showrunner/showrunner/browser_scout.py) | Add `_safe_trending_map()`. `snapshot_page` calls both repo_map and trending_map. `PageSnapshot.trending_map: TrendingMap \| None` added |
| [episode_capture.py](../../showrunner/showrunner/episode_capture.py) | Add `capture_trending(executor) -> TrendingBundle`. In `capture_repo`, after outline build, parallel-prefetch `peek_link` on outline links matching curiosity heuristic (homepage, demo, playground, try-it, live, exact match to bundle.homepage_url). Attach `peek: LinkPeek \| None` to outline entries |
| [episode_pipeline.py](../../showrunner/showrunner/episode_pipeline.py) | Add `produce_trending_pick(executor, client, memory) -> tuple[TrendingEntry, Scene]` |
| [episode_author.py](../../showrunner/showrunner/episode_author.py) | Extend `CUE_INTENT_KINDS` with `"visit_link"`; extend `_parse_cue_intent` to preserve `visit_link_url` |
| [episode_grounder.py](../../showrunner/showrunner/episode_grounder.py) | Handle `visit_link` cue_intents → deterministic click+back pair. Reject `mailto:` / `javascript:` URLs at grounding time |
| [tools/run_autonomous_loop.py](../../showrunner/tools/run_autonomous_loop.py) | Wire `episode_transitions.author_transition` into producer setup. New CLI flags: `--autonomous-trending-on-empty`, `--callback-on-duplicates`. New env vars: `SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY`, `SHOWRUNNER_CALLBACK_ON_DUPLICATES`. Both default ON when `--episode-mode` is set |

---

## Data flow

### Compile-ahead trigger sequence

```
[pusher_worker pushes scene S]
       │
       ▼
  _maybe_kick_compile_ahead():
       conditions met (runway<45, deque empty, stream complete)?
              │ yes
              ▼
       asyncio.create_task(_compile_next_episode_streaming())
              │
       returns immediately — pusher continues serving S's audio
```

### Compile branches by TransitionKind

The selector (above) returns one primary source already carrying any prepended CALLBACK scene in `transition_scenes`. The compile step dispatches by `source.transition` (which is always one of three primary kinds):

```
source = _select_next_episode_source()      # primary + optional callback prepend
   │
   ├─ DIRECT_ACK (bad_url):
   │      queue source.transition_scenes (callback prepend, if any, + apology)
   │      mark_skipped(reason="callback") for callback rows
   │      mark_skipped(reason="bad_url") for the bad row
   │      no roast, return
   │
   ├─ DIRECT_ACK (seed):
   │      queue source.transition_scenes (callback prepend, if any, + ack)
   │      mark_skipped(reason="callback") for callback rows
   │      stream roast for source.url
   │
   ├─ GOOGLE_ACK:
   │      author the google-search scene (if not already authored in Phase B)
   │      queue source.transition_scenes (callback prepend, if any, + google scene)
   │      mark_skipped(reason="callback") for callback rows
   │      stream roast for source.url (capture happens after click lands)
   │
   └─ TRENDING_BROWSE:
          (TrendingMap already cached by trending preflight during prior audio)
          author_transition(BROWSE + PICK with map) → 2 scenes
          queue source.transition_scenes (callback prepend, if any, + browse + pick)
          mark_skipped(reason="callback") for callback rows
          stream roast for picked entry.repo_url
```

`mark_skipped(reason="callback")` only fires AFTER all `transition_scenes` are queued successfully. If queuing fails (transition author + template fallback both fail), callback rows stay pending — the next compile-ahead will see them again. Bounded by `ShowLedger` size; can't loop forever because the ledger turns over.

### Trending preflight (parallel to prior audio)

A separate single-flight task fired from `_pusher_worker` *eagerly* — earlier than compile-ahead — so the TrendingMap is cached *before* compile-ahead's TRENDING_BROWSE branch needs it.

**Fires when ALL hold** (checked after each push):
- `_autonomous_trending_on_empty is True`
- `_pending_trending_map is None`
- `_trending_preflight_task is None OR _trending_preflight_task.done()`
- `chat_queue.peek_head() is None` (no chat to interrupt)
- `_episode_seeded is True` (past the seed bootstrap)

When fired:

```
preflight_executor.execute(BrowserCue(op="navigate",
                                       target="https://github.com/trending"))
snapshot = preflight_executor.snapshot()             # parses trending_map
filtered = snapshot.trending_map.filter_against(
              frozenset(s.repo for s in ShowLedger.recent(n=max_history))
           )
filtered = filtered.filter_low_signal()              # drop language=None / empty desc
self._pending_trending_map = filtered                # consumed by next TRENDING_BROWSE compile
```

The task is *eager* (fires as soon as conditions allow, not gated on runway<45) because trending preflight is cheap (~3s hidden-executor work, no LLM call) and we want the map ready long before the compile-ahead trigger fires. Compile-ahead then uses the cached map without re-navigating.

If the cache gets stale (e.g., 30 minutes since last preflight), the next TRENDING_BROWSE compile re-fires the preflight. v1: invalidate after the cached map is consumed (one-shot); future plan can add TTL.

Empty filtered map → `_pending_trending_map = TrendingMap(entries=(), …)` — compile-ahead's TRENDING_BROWSE branch returns `None` (no episode), falls through to reactive. No infinite retry loop.

### Link curiosity flow

```
[capture_repo finishes outline]
       │
       ▼
  for each outline entry of kind="link" matching curiosity heuristic:
       parallel httpx.get(url, timeout=1s, max_bytes=30KB)  [≤5 concurrent]
       attach peek: LinkPeek | None to outline entry
       │
       ▼
[author_episode_stream sees peeks in user payload]
       │
       ▼
LLM may emit cue_intent with kind="visit_link":
   {"kind": "visit_link", "text": "tinyspeck.com",
    "anchor": "their actual homepage", "visit_link_url": "https://..."}
       │
       ▼
[grounder maps visit_link → deterministic cue pair]:
   scene N:    click (or new_tab) on the link's stable selector
               + wander for ~3s of narration on destination
   scene N+1:  back (or close_tab) anchored to opening word
```

### New state on AutonomousLoop

| Field | Type | Purpose |
|---|---|---|
| `_pending_trending_map` | `TrendingMap \| None` | Cached between preflight and pick authoring; cleared after use |
| `_trending_preflight_task` | `asyncio.Task \| None` | Single-flight guard for hidden-executor navigation |
| `_callback_enabled` | `bool` | From `--callback-on-duplicates`; default True in episode mode |
| `_autonomous_trending_on_empty` | `bool` | From `--autonomous-trending-on-empty`; default True in episode mode |

---

## Error handling, degradation, telemetry

### Telemetry — every new flow logs

| Event | Fields |
|---|---|
| `episode.link_peek_start` | url, timeout_sec |
| `episode.link_peek_done` | url, status_code, content_type, chars, elapsed_sec |
| `episode.link_peek_failed` | url, reason (timeout/http_error/non_html/exception), elapsed_sec |
| `episode.trending_preflight_start` | period |
| `episode.trending_preflight_done` | total_entries, filtered_entries, elapsed_sec |
| `episode.trending_preflight_failed` | error, elapsed_sec |
| `episode.trending_pick` | repo_slug, rank, reason |
| `episode.transition_authored` | kind, scenes, words, elapsed_sec |
| `autonomous_loop.compile_ahead_kicked` | runway_sec, source_kind |
| `autonomous_loop.callback_collapsed` | count, repo_slugs, submitters |
| `autonomous_loop.visit_link_grounded` | scene_id, url, cue_pair (click,back) |
| `autonomous_loop.transition_fallback` | kind, reason (gate_name) |

All also emit through `_emit_debug` for M1 /debug mirroring.

### Gates the new scenes pass through

Transition scenes are authored out-of-band so they skip roast-specific gates (verdict_eligibility, anti-repeat against last 4 roast scenes). They DO pass:

| Gate | Applies to | Why |
|---|---|---|
| `anti_repeat.check_narration` vs `recent_spoken_texts` | All kinds | Avoid "the page is up. let's see" twice in a row |
| Speech length (16-26s) | GOOGLE_ACK, TRENDING_BROWSE pick scene, CALLBACK | Runtime can't push <6s scenes cleanly |
| `cue_intents[i].text` ∈ outline/bundle | TRENDING_BROWSE pick scene | Picked headline must be a real card on the trending page |
| Late-anchor enforcement | All kinds with page-changing cue | Existing `_find_late_anchor` rule |

A failed-gate scene falls back to a deterministic template (existing `_SCOUT_HANDOFF_VARIANTS` pattern). The page-changing cue still fires.

### Broken vs recoverable

| Failure | Severity | Recovery |
|---|---|---|
| `peek_link` returns None for ALL links | Recoverable | Author writes without peeks; roast proceeds |
| Trending preflight returns empty (all dups filtered) | Recoverable | `_select_next_episode_source` returns None → reactive |
| Trending pick LLM emits invalid repo_slug | Recoverable | Pick rank-1 deterministically |
| Transition scene fails gate AND template fallback | Recoverable | Push template scene; page transition still fires |
| Visible click on trending entry's selector fails | Recoverable | `BrowserExecutor` falls back to `navigate(repo_url)` (existing) |
| Hidden `BrowserExecutor` raises during preflight | **Broken** | Log + emit_debug, full reactive fallback this compile cycle. Next compile-ahead retries. |
| `_episode_stream_task` already in flight when compile-ahead fires | No-op | Existing guard at line 1265 |

### Degradation ladder for TRENDING_BROWSE

1. **Ideal:** preflight → pick → 2 scenes (browse + click) → roast streams
2. **Pick LLM slow (>10s):** browse scene pushes first; pick arrives just-in-time
3. **Pick LLM fails:** rank-1 deterministic + templated pick narration
4. **Preflight fails:** drop branch entirely; reactive until next compile-ahead
5. **Trending page broken:** preflight returns empty map (JS-eval timeout); same as #4

Each rung emits one log event so an operator can read the live log and see *which* rung the system landed on.

### Mid-episode visit_link failures

A `visit_link` click that lands on a 404 still fires the grounder's follow-up `back` cue (browser history works regardless). Narration on the destination is generic enough to read fine even if the page is broken — audience sees a brief detour. `mailto:` / `javascript:` URLs are rejected at grounding time, never become cues.

---

## Testing strategy

Baseline before this work: **687 tests passing** (per Plan 6 completion). Target: net-positive (~30–40 new tests), zero regressions. Default run: `uv run pytest -q` from `showrunner/`. Live tests opt-in: `uv run pytest -m live -q`.

### New test files

| File | Coverage | ~LoC |
|---|---|---|
| `tests/test_trending_map.py` | Dataclass shape; `ShowLedger.recent()` filter (no/full/partial overlap); rank-1 fallback ordering | ~80 |
| `tests/test_episode_transitions.py` | Each of 4 `TransitionKind` paths: dispatch routing, prompt body assertions, parse output → Scene, gate failure → template fallback | ~200 |
| `tests/test_link_peek.py` | `respx`-mocked: 200 HTML, timeout→None, non-HTML→None, 404→None, exception→None. Concurrent peeks ≤5 cap | ~120 |
| `tests/test_browser_scout_trending.py` | Mock playwright page with fixture HTML; assert `_safe_trending_map` returns N entries with valid slug/rank/headline/language/selector; off-trending URL → None | ~100 |
| `tests/test_episode_capture_trending.py` | `capture_trending` returns `TrendingBundle` with entries; link pre-fetch attaches `peek` to curiosity-matched links; non-matching get no peek | ~80 |
| `tests/test_episode_grounder_visit_link.py` | `visit_link` cue_intent → deterministic (click, wait) on scene N + (back) prepended to N+1; mailto:/javascript: rejected | ~90 |
| `tests/test_callback_collapse.py` | `_select_next_episode_source` walking chat queue: 1 dup → 1 callback + next; 2 dups → 1 collapsed scene naming both; ≥4 dups → "X and N others"; mark_skipped(reason="callback") for each consumed row | ~120 |

### Modifications to existing tests

| File | New cases |
|---|---|
| `tests/test_autonomous_loop_episode.py` | `_maybe_kick_compile_ahead` fires under conditions; idempotent guard; TRENDING_BROWSE two-step compile produces ack+pick+roast in deque order; trending preflight failure → reactive fallback; visit_link cues land in pushed scenes |
| `tests/test_run_autonomous_loop_layout.py` | New CLI flags parse; env vars work; both flags default ON when `--episode-mode` is set |
| `tests/test_episode_author.py` | `CUE_INTENT_KINDS` accepts `"visit_link"`; parser preserves `visit_link_url`; payload extends correctly |

### Critical test contracts

1. **Compile-ahead is fire-and-forget.** `_maybe_kick_compile_ahead` returns within 10ms (no await on inner compile).
2. **Compile-ahead is idempotent.** Two calls in succession produce exactly one `_episode_stream_task`.
3. **Lazy fallback still works.** With pusher worker disabled, the line-1598 lazy call still kicks compile when deque empties.
4. **Trending filter is anti-recursive.** When ShowLedger covers all 25 trending picks, `_safe_trending_map` filter returns empty → `_select_next_episode_source` returns None → reactive.
5. **Callback collapse mark_skipped is atomic-ish.** On a SQLite error mid-collapse, the not-yet-marked rows stay pending; the callback scene that names already-collapsed rows still fires.
6. **visit_link survives author dropping the next scene.** If `visit_link` is on the LAST scene of an episode, the grounder appends the `back` cue to the SAME scene anchored late, so the avatar lands back on the repo before the verdict.
7. **peek_link always logs.** Every entry/exit emits a log line. A silent None-return is a bug.

### Live tests (`@pytest.mark.live`, skipped by default)

| Test | What it does | Cost |
|---|---|---|
| `test_trending_parse_live.py` | Real Chromium navigates `github.com/trending`; asserts ≥10 valid entries | ~3s |
| `test_anthropic_transitions_live.py` | One real Anthropic call per `TransitionKind` (4 calls); asserts each returns parseable `Scene(s)` | ~$0.10 |
| `test_peek_link_live.py` | Real httpx against `example.com` (static) and a known SPA (e.g. `vercel.com`); asserts static → non-None, SPA → None+log | ~2s |

Run on-demand: `uv run pytest -m live -q` (~7 tests, ~30s wall time). Gated on `ANTHROPIC_API_KEY` env var for Anthropic ones.

### Explicit non-scope in v1

- `verdict_store.sqlite` (the module doesn't exist; Plan 7)
- 20+ episode long-soak (manual only)

### Manual smoke checklist

After unit tests pass, operator runs:

```bash
cd showrunner && ../activity_screen/.venv/bin/python -m tools.run_autonomous_loop \
   --headed --episode-mode --autonomous-trending-on-empty \
   --episode-seed-url https://github.com/astral-sh/ruff
```

Watch for:
1. Seed episode runs (ruff) → verdict speaks → audio finishes
2. `autonomous_loop.compile_ahead_kicked` at runway<45 during ruff audio
3. `episode.trending_preflight_done` within ~3s
4. `episode.transition_authored kind=trending_browse` within ~5s
5. Visible browser navigates to `/trending` mid-narration
6. Pick scene plays; cursor clicks a trending repo card
7. New repo's roast streams (~12–15s to first scene)
8. No `session_clock.backward_jump_rejected`
9. No HLS watchdog tier-3 reattach

Then with a fake chat queue (row1=fresh, row2=dup of seed, row3=fresh):
1. GOOGLE_ACK transition visible (new_tab + typing into google)
2. Row2 collapses into callback scene naming the submitter — `autonomous_loop.callback_collapsed count=1`
3. Row3 episode follows immediately, no stuttering

---

## Files summary

**New:**
- `showrunner/showrunner/trending_map.py`
- `showrunner/showrunner/episode_transitions.py`
- `showrunner/showrunner/link_peek.py`
- `showrunner/tests/test_trending_map.py`
- `showrunner/tests/test_episode_transitions.py`
- `showrunner/tests/test_link_peek.py`
- `showrunner/tests/test_browser_scout_trending.py`
- `showrunner/tests/test_episode_capture_trending.py`
- `showrunner/tests/test_episode_grounder_visit_link.py`
- `showrunner/tests/test_callback_collapse.py`
- `showrunner/tests/live/test_trending_parse_live.py`
- `showrunner/tests/live/test_anthropic_transitions_live.py`
- `showrunner/tests/live/test_peek_link_live.py`

**Modified:**
- `showrunner/showrunner/autonomous_loop.py` (compile-ahead trigger, 4-branch source selection, callback collapse, TRENDING_BROWSE compile branch, new state fields)
- `showrunner/showrunner/browser_scout.py` (`_safe_trending_map`)
- `showrunner/showrunner/episode_capture.py` (`capture_trending`, link pre-fetch attach)
- `showrunner/showrunner/episode_pipeline.py` (`produce_trending_pick`)
- `showrunner/showrunner/episode_author.py` (`CUE_INTENT_KINDS` += `visit_link`)
- `showrunner/showrunner/episode_grounder.py` (`visit_link` → deterministic click+back pair)
- `showrunner/tools/run_autonomous_loop.py` (CLI flags + env vars + producer wiring)
- `showrunner/tests/test_autonomous_loop_episode.py` (new test cases)
- `showrunner/tests/test_run_autonomous_loop_layout.py` (CLI/env tests)
- `showrunner/tests/test_episode_author.py` (visit_link cases)

**Unchanged contracts (explicit):**
- Reactive runtime, safe_fallback, push pipeline
- Episode mode default OFF
- `ShowLedger` Plan 6 contract
- `author_episode_stream` / `produce_episode_stream` signatures
- Existing chat-ack lazy/fire-time generation pattern
- One-shot path (`_compile_next_episode`) — kept for tests and the non-streaming producer

---

## Open follow-ups (NOT in v1 scope)

- **Plan 7:** `verdict_store.sqlite` for durable cross-session memory.
- **Plan 8 (tentative):** richer trending narration (commentary while scrolling, multi-card highlights before picking).
- **Plan 9 (tentative):** `hunt_scroll` / `skim_scroll` cue ops for theatrical scroll motion (from the older review §4).
