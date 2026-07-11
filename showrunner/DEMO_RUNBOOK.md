# Showrunner Demo Runbook

**Updated 2026-05-28.** The scripted-show path documented in earlier versions of this file (`run_scripted_show`, `--segments`) is legacy — the steady-state target is the **autonomous loop** with episode mode + optional chat. This file covers both quick smoke and the full loop.

## What it proves

- The avatar speaks text sent through HeyGen Avatar Realtime.
- HeyGen word timestamps drive browser cues on the HLS/player clock.
- The visible browser performs real Playwright actions: navigate, click, type, scroll, highlight, visit_link.
- Episodes (one-LLM-call cinematic roasts) and §7+§8 transitions (chat ack / Google search / autonomous trending pick / callbacks) all wire end-to-end.
- Verdicts persist to `state/verdicts.sqlite`, hydrate `ShowLedger` on next boot (Plan 8 — cross-session anti-repeat).

## Pre-reqs

- Module 1 (`stream_orchestrator`) running on `:8765` — start with `scripts/02-start-avatar.sh`. Wait for `supervisor.session_ready`.
- A populated `.env` at the repo root (`cp .env.example .env && $EDITOR .env`) — at minimum `ANTHROPIC_API_KEY`. For chat, add the four Twitch vars + `SHOWRUNNER_EPISODE_MODE=true` + `CHAT_QUEUE_DB=state/chat_queue.sqlite`.
- One-time: `cd showrunner && uv sync && uv run playwright install chromium`.

## Three terminals (the standard live workflow)

### Terminal 1 — avatar

```bash
scripts/02-start-avatar.sh 2>&1 | tee logs/live-run/avatar.log
```

### Terminal 2 — showrunner (autonomous, episode mode)

```bash
source .env && scripts/03-run-autonomous-show.sh 2>&1 | tee logs/live-run/showrunner.log
```

Watch for these boot lines confirming the wiring is engaged:

| Line | Meaning |
|---|---|
| `verdict_store_opened db=…/state/verdicts.sqlite` | Plan 7 — durable leaderboard backing store ready |
| `show_ledger.hydrated count=<N> max_history=6` | Plan 8 — prior verdicts loaded from `verdicts.sqlite` |
| `chat_queue_opened db=…/state/chat_queue.sqlite` | Chat consumption ENGAGED — Module 4 rows will be served |
| `cost_cap_enabled daily_token_cap=<N>` | Anthropic budget guard active (set via `SHOWRUNNER_COST_DAILY_TOKEN_CAP`) |

If `chat_queue_opened` is missing but you started Module 4, you forgot `SHOWRUNNER_EPISODE_MODE=true` and/or `CHAT_QUEUE_DB=...` in env.

### Terminal 3 (optional) — chat ingester (Module 4)

```bash
source .env && scripts/05-run-chat-ingester.sh
```

Look for `twitch_reader.joined channel=#<your channel>` and `chat_ingester.enqueued ...` when a viewer drops a github URL.

## Smoke without Twitch — fake a chat row

Don't want to wait for a real viewer? Insert a row directly:

```bash
sqlite3 state/chat_queue.sqlite <<'SQL'
INSERT INTO chat_requests
  (enqueued_at, twitch_user, twitch_msg_id, github_url, github_repo,
   ack_text, ack_source, status, schema_version)
VALUES
  (datetime('now'), 'testuser', 'manual-test-001',
   'https://github.com/tinygrad/tinygrad', 'tinygrad/tinygrad',
   'testuser dropped a repo.', 'manual', 'pending', 1);
SQL
```

Within seconds the showrunner's `_select_next_episode_source` should pick it up: GOOGLE_ACK transition fires, avatar names `@testuser`, opens a Google tab, clicks the first github result, roasts tinygrad.

## OBS scene composition

Reference: [docs/operations/mac-mini-setup.md § OBS scene composition](../docs/operations/mac-mini-setup.md). Short version:

- **Window Capture** of the controlled Chromium window (the GitHub page)
- **Browser Source** `http://127.0.0.1:8765/` (the avatar wrapper, full canvas)
- **Browser Source** `http://127.0.0.1:8765/captions` (1920×220, lower third)
- **Browser Source** `http://127.0.0.1:8765/overlay/leaderboard` (transparent, shows top 5 verdicts)
- **Browser Source** `http://127.0.0.1:8765/overlay/queue` (transparent, shows NOW ROASTING / UP NEXT)
- **Browser Source** `http://127.0.0.1:8765/debug` — eye-check tool only, NOT for OBS

## Output artifacts

Real-run logs live under `logs/live-run/`:

| File | Contents |
|---|---|
| `logs/live-run/showrunner.log` | line-formatted INFO/WARNING events — operator inspection |
| `logs/live-run/trace/timeline.jsonl` | structured per-event JSON (every push, cue, browser_action, m1_push) |
| `logs/live-run/trace/summary.json` | post-run rollup |
| `logs/live-run/avatar.log` | M1 / HeyGen session lifecycle |
| `state/verdicts.sqlite` | durable per-repo verdicts (the leaderboard backing store) |
| `state/chat_queue.sqlite` | Module 4's chat_requests queue |

Useful checks while running:

```bash
# Top 3 verdicts on the leaderboard right now
sqlite3 state/verdicts.sqlite \
  "SELECT repo, score, submitter FROM repo_scores WHERE id IN (SELECT MAX(id) FROM repo_scores GROUP BY repo) ORDER BY score DESC LIMIT 3"

# Chat queue: pending submissions
sqlite3 state/chat_queue.sqlite \
  "SELECT id, twitch_user, github_repo, status FROM chat_requests WHERE status='pending' ORDER BY id"

# Live cue stream
curl -N http://127.0.0.1:8765/activity/segments
```

## End-to-end smoke + extended scenarios

For the structured §7+§8 manual smoke checklist (autonomous trending fallback, mixed-chat-queue scenarios, callback collapse), see [MANUAL_SMOKE_TRANSITIONS.md](MANUAL_SMOKE_TRANSITIONS.md).

## Common gotchas

- **"Chat ingester is running but the avatar ignores submissions."** Missing `SHOWRUNNER_EPISODE_MODE=true` or `CHAT_QUEUE_DB=state/chat_queue.sqlite` in the showrunner's env. Both terminals need `source .env` from the same file.
- **"Leaderboard shows stale demo rows."** Wipe `state/verdicts.sqlite` once before the first real run: `sqlite3 state/verdicts.sqlite "DELETE FROM repo_scores"`. The fixtures from 2026-05-27 hydrate into `ShowLedger` and skew the early trending picks.
- **Twitch token rejected.** Tokens from twitchtokengenerator.com expire ~60 days. Look for `twitch_reader.auth_failed` and regenerate with `chat:read` scope.
- **Marker drift.** Marker events in `trace/timeline.jsonl` should report `fire_path: "A-player"`. Large marker drift means the player anchor is unhealthy — see [TECHNICAL_OVERVIEW.md](../TECHNICAL_OVERVIEW.md).
