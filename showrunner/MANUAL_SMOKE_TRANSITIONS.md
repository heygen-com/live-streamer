# Manual Smoke — Episode Transitions & Autonomous Discovery (§7+§8)

Run after the §7+§8 tasks ship. Pre-req: unit suite green (`cd showrunner && uv run pytest -q` → 896 passing as of 2026-05-28; Plan 8 + Notifier wiring + beat-uniqueness + grounder drop telemetry all landed).

This doc uses the standard **4-terminal workflow**. Only **Terminal 2** changes between scenarios; Terminals 1, 3, 4 stay identical.

---

## Standing terminals (start these FIRST, leave them running)

### Terminal 1 — HeyGen avatar

```bash
scripts/02-start-avatar.sh 2>&1 | tee logs/live-run/avatar.log
```

### Terminal 3 — End-to-end trace

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner && \
uv run python -m tools.trace_live_e2e \
  --duration-sec 900 \
  --include-word-text \
  --out-dir /Users/ularkimsanov/Desktop/live-streamer/logs/live-run/trace \
  2>&1 | tee /Users/ularkimsanov/Desktop/live-streamer/logs/live-run/trace.log
```

### Terminal 4 — Media playback monitor

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner && \
uv run python -m tools.measure_media_playback \
  --duration-sec 900 \
  --url 'http://127.0.0.1:8765/?debug=1&clock=off&player_id=media-monitor' \
  --out-jsonl /Users/ularkimsanov/Desktop/live-streamer/logs/live-run/media.jsonl \
  --summary /Users/ularkimsanov/Desktop/live-streamer/logs/live-run/media-summary.json \
  2>&1 | tee /Users/ularkimsanov/Desktop/live-streamer/logs/live-run/media.log
```

---

## Scenario A — Autonomous trending fallback (no chat queue)

### Terminal 2

```bash
SHOWRUNNER_MIN_INTER_PUSH_SEC=3 \
SHOWRUNNER_MAX_SCENES=0 \
SHOWRUNNER_TIMEOUT_SEC=900 \
scripts/03-run-autonomous-show.sh --native-viewport \
  --episode-mode \
  --episode-seed-url https://github.com/astral-sh/ruff \
  --initial-url https://github.com/astral-sh/ruff \
  --autonomous-trending-on-empty \
  2>&1 | tee logs/live-run/showrunner.log
```

The only thing new vs your normal run: **`--autonomous-trending-on-empty`** appended before the `2>&1`. Everything else is your standard episode-mode invocation.

### What to watch — `logs/live-run/showrunner.log` in order:

| # | Log line (grep target) | When |
|---|---|---|
| 1 | `episode.capture url=https://github.com/astral-sh/ruff` | Seed episode begins (~T+1s) |
| 2 | `autonomous_loop.episode_stream_first_scene` | First ruff scene ready (~T+12-15s) |
| — | Avatar speaks; ruff roast plays through (4-6 scenes + verdict) | ~T+15s..T+150s |
| 3 | `autonomous_loop.compile_ahead_kicked runway_sec=<below 45>` | **NEW** — fires DURING ruff audio |
| 4 | `episode.trending_preflight_start period=today` | **NEW** — hidden executor navigates |
| 5 | `episode.trending_preflight_done total_entries=<≥15> filtered_entries=<≥10>` | **NEW** |
| 6 | `episode.transition_authored kind=trending_browse status=ok scenes=2` | **NEW** |
| 7 | `episode.trending_pick slug=<owner/name> rank=<1..15>` | **NEW** |
| 8 | Avatar narrates "Chat is quiet…"; visible browser navigates to `/trending` | |
| 9 | Cursor clicks the chosen card; URL changes to picked repo | |
| 10 | `autonomous_loop.episode_stream_first_scene url=<picked>` | Next roast streams |

**Cross-check Terminal 3 (`trace.log`):** Each event in §A should appear as a `showrunner_debug` timeline entry. The `episode.trending_*` events go through `_emit_debug` so they land on M1's `/debug/showrunner_event` and into the trace JSON at `logs/live-run/trace/`.

**Cross-check Terminal 4 (`media.log`):** No `session_clock.backward_jump_rejected`. No HLS watchdog tier-3 reattach. `media-summary.json` should show continuous playback during the trending transition.

**FAIL signals (any of these = bug, gather logs):**
- `episode.trending_preflight_failed` (only OK if /trending itself is broken)
- `autonomous_loop.trending_branch_no_map` (preflight didn't run before compile)
- `autonomous_loop.trending_pick_empty` (LLM pick + rank-1 fallback both gave up)
- Avatar speaks ruff verdict, then dead air > 5s before trending scene starts (compile-ahead didn't fire)

---

## Scenario B — Chat queue with mixed fresh/duplicate rows

Pre-condition: the **chat ingester** must be running and writing to `/tmp/chat.sqlite` (or wherever `CHAT_QUEUE_DB` points). Pre-load 3 rows in this exact order:

1. `caddyserver/caddy` (fresh)
2. `astral-sh/ruff` (duplicate of seed → should collapse to callback)
3. `denoland/deno` (fresh)

### Terminal 2

```bash
SHOWRUNNER_MIN_INTER_PUSH_SEC=3 \
SHOWRUNNER_MAX_SCENES=0 \
SHOWRUNNER_TIMEOUT_SEC=900 \
CHAT_QUEUE_DB=/tmp/chat.sqlite \
scripts/03-run-autonomous-show.sh --native-viewport \
  --episode-mode \
  --episode-seed-url https://github.com/astral-sh/ruff \
  --initial-url https://github.com/astral-sh/ruff \
  --callback-on-duplicates \
  2>&1 | tee logs/live-run/showrunner.log
```

`--callback-on-duplicates` is already ON by default when `--episode-mode` is set — the explicit flag here just makes the smoke audit unambiguous.

### What to watch — `logs/live-run/showrunner.log` after the ruff seed episode finishes:

| # | Log line | What happens visually |
|---|---|---|
| 1 | `autonomous_loop.callback_collapsed count=1 repo_slugs=[astral-sh/ruff] submitters=[<u2>]` | (between row 1 and row 3 episodes) |
| 2 | Avatar: "ari, we already did ruff. 28 out of 100. Moving on." (~12s) | Callback scene plays |
| 3 | `episode.transition_authored kind=google_ack` for `denoland/deno` (NOT for ruff) | |
| 4 | Visible browser: new tab opens, query typed into Google, first GitHub result clicked | |
| 5 | `autonomous_loop.episode_stream_first_scene url=https://github.com/denoland/deno` | denoland roast streams |
| 6 | `chat_request_queue` row 2 (ruff dup) status = `skipped reason=callback` | Verifies mark_skipped fired |

You can verify row 2's status from a separate shell:
```bash
sqlite3 /tmp/chat.sqlite "SELECT id, github_repo, status, fired_reason FROM chat_requests ORDER BY id"
```
Expected: row 1 `fired`, row 2 `skipped` (reason `callback`), row 3 `fired`.

**FAIL signals:**
- Avatar starts roasting ruff a second time (callback collapse didn't fire)
- Row 2 stays `pending` after the run (`mark_skipped(reason='callback')` failed)
- `autonomous_loop.callback_mark_skipped_failed` in the log
- Two consecutive `episode.transition_authored kind=google_ack` events (no callback prepend)

---

## Scenario C — Visit-link curiosity beat

Pick a repo with a known homepage link the README references. `tinygrad/tinygrad` is good: it links to `tinygrad.org`.

### Terminal 2

```bash
SHOWRUNNER_MIN_INTER_PUSH_SEC=3 \
SHOWRUNNER_MAX_SCENES=0 \
SHOWRUNNER_TIMEOUT_SEC=900 \
scripts/03-run-autonomous-show.sh --native-viewport \
  --episode-mode \
  --episode-seed-url https://github.com/tinygrad/tinygrad \
  --initial-url https://github.com/tinygrad/tinygrad \
  2>&1 | tee logs/live-run/showrunner.log
```

No new flag — link curiosity is on by default whenever a curiosity-keyword link (`homepage`/`demo`/`playground`/`live`/`site`/`preview`) appears in the README outline.

### What to watch — `logs/live-run/showrunner.log`:

| # | Log line | Notes |
|---|---|---|
| 1 | `episode.link_peek_start url=https://tinygrad.org/` | During capture, before the author call |
| 2 | `episode.link_peek_done url=https://tinygrad.org/ status_code=200 chars=<N>` | httpx fetch succeeded |
| 3 | (optional) `episode.author_*` produces a scene with `kind: visit_link` cue_intent | The LLM CHOSE to use the peek |
| 4 | (when 3 fires) `autonomous_loop.visit_link_grounded scene_id=<N> op_pair=(click,back)` | Grounder emitted the deterministic pair |
| 5 | Visible browser: briefly navigates to `tinygrad.org`, ~3s wander, then `back` returns to repo | All within the SAME scene's narration |
| 6 | Next scene plays with browser already on the repo | No "next scene starts on tinygrad.org then jumps back" beat |

**Design note (important):** the back cue is on the **same scene** as the click (not prepended to scene N+1). This is the §7+§8 design — the avatar visits, narrates briefly on the destination, the `back` fires anchored to the LAST 2-3 words of THAT narration, then the next scene begins on the repo. Grep:
```
grep "visit_link_grounded" logs/live-run/showrunner.log
grep "episode.scene_grounded.*click.*back" logs/live-run/showrunner.log
```
Both the click and back cues should appear in the SAME `episode.scene_grounded` log line's `cue_targets=[...]` list.

**FAIL signals:**
- Avatar gets stuck on `tinygrad.org` past the end of the scene (missing `back` cue)
- `mailto:` or `javascript:` URL in a `visit_link` cue (grounder rejection failed — should drop the cue silently)
- `episode.link_peek_failed reason=timeout` for every link (httpx timeout too tight for your network — `peek_link` `timeout_sec` is 1.0; bump if needed)

---

## After-action review

If any scenario fails, gather **all four** logs from `logs/live-run/`:
- `avatar.log` (Terminal 1) — HeyGen session state
- `showrunner.log` (Terminal 2) — the loop's decision events
- `trace.log` + `trace/*.json` (Terminal 3) — timeline cross-reference
- `media.log` + `media.jsonl` + `media-summary.json` (Terminal 4) — playback continuity

Plus the M1 /debug mirror for the failing scene:
```bash
curl http://127.0.0.1:8765/debug/showrunner_event 2>&1 | tail -200
```

Report all of them verbatim. Don't delete the logs — the trace JSON is the only place the raw LLM responses are captured.

---

## Quick reference — log lines added by §7+§8

| Event | Where | Meaning |
|---|---|---|
| `autonomous_loop.compile_ahead_kicked` | showrunner.log | Pusher fired the early compile |
| `episode.trending_preflight_start` / `_done` / `_failed` | showrunner.log | Hidden /trending navigation |
| `episode.transition_authored kind=<kind> status=ok` | showrunner.log | Mini-episode author returned |
| `episode.trending_pick slug=<owner/name>` | showrunner.log | LLM picked a trending repo |
| `autonomous_loop.callback_collapsed count=N` | showrunner.log | N duplicate chat rows folded into one callback |
| `autonomous_loop.callback_mark_skipped_failed` | showrunner.log | (FAIL) — SQLite error marking callback row skipped |
| `episode.link_peek_start` / `_done` / `_failed` | showrunner.log | Per-link httpx fetch lifecycle |
| `autonomous_loop.visit_link_grounded` | showrunner.log | Grounder mapped visit_link → click+back |
| `autonomous_loop.trending_branch_no_map` | showrunner.log | (FAIL likely) — preflight didn't cache in time |
