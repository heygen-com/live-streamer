# Showrunner Demo Runbook

This is the first OBS-ready path for the browser streamer demo.

## What It Proves

- The avatar speaks text sent through HeyGen Avatar Realtime.
- HeyGen word timestamps drive browser cues on the HLS/player clock.
- The visible browser performs real Playwright actions: navigate, click, type, scroll, highlight.
- Events are logged to SQLite for later audit and memory work.

## Start Module 1

From `stream_orchestrator/`:

```bash
.venv/bin/python -m stream_orchestrator
```

Wait until logs show `supervisor.session_ready`.

## Run The Browser Show

From `showrunner/`:

```bash
../activity_screen/.venv/bin/python -m tools.run_scripted_show --headed --segments 1
```

Use `--segments 3` for the full scripted pass. It may wait between segments while HeyGen runway drains.

## OBS Layout

- Browser/activity window: capture the headed Playwright browser full screen.
- Avatar window: `http://127.0.0.1:8765/` from `stream_orchestrator`, placed in a corner.
- Captions: `http://127.0.0.1:8765/captions`, optional transparent overlay.
- Debug: `http://127.0.0.1:8765/debug`, not for production scene.

## Output Artifacts

Default files:

- `/tmp/showrunner_scripted_show.sqlite`
- `/tmp/showrunner_scripted_show_markers.jsonl`
- `/tmp/showrunner_scripted_show.png`

Useful checks:

```bash
sqlite3 /tmp/showrunner_scripted_show.sqlite \
  "select type, segment_id from event_log order by created_at;"
```

```bash
sed -n '1,10p' /tmp/showrunner_scripted_show_markers.jsonl
```

Marker events should report `fire_path: "A-player"`. Large marker drift means the player anchor is unhealthy.
