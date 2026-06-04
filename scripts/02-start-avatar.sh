#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Auto-archive the previous run's artifacts. M1 is always the first
# process started in the 4-terminal capture sequence, so rotating logs
# here means every fresh run starts clean without the operator having
# to remember an mv command. Skip if logs/live-run is already empty or
# missing (re-runs of this script don't pile up empty archives).
if [ -d "$ROOT/logs/live-run" ] && [ -n "$(ls -A "$ROOT/logs/live-run" 2>/dev/null)" ]; then
  stamp="$(date +%Y%m%d-%H%M%S)"
  mv "$ROOT/logs/live-run" "$ROOT/logs/live-run-archived-$stamp"
  echo "Archived previous run -> logs/live-run-archived-$stamp"
fi
# 2026-06-04: prune old archives so a hands-off 7-day run can't fill the disk
# with archived dirs (they were never cleaned — 254 dirs / 541MB had piled up).
# Keep the newest 20; mirrors the keep=20 policy _archive_run_artifact already
# uses for event_log. `|| true` so a no-match never aborts the start (set -e).
ls -dt "$ROOT"/logs/live-run-archived-* 2>/dev/null | tail -n +21 | xargs rm -rf 2>/dev/null || true
mkdir -p "$ROOT/logs/live-run"

cat <<'EOF'
Starting Module 1: HeyGen session manager and OBS browser sources.

Open after session_ready:
  avatar:   http://127.0.0.1:8765/
  captions: http://127.0.0.1:8765/captions
  debug:    http://127.0.0.1:8765/debug

Stop with Ctrl-C. Teardown should send final=true and cancel if needed.
EOF

cd "$ROOT/stream_orchestrator"
export STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE=1
# Tee M1's stdout+stderr to logs/live-run/avatar.log so a MANUAL run captures
# M1's side of the story (the /control/video_started anchor POSTs, player-clock
# computation, freezes, tracebacks) — not just the terminal scrollback. Until
# now only the launchd plist redirected this; a hand-run soak left avatar.log
# empty exactly when it mattered (2026-06-01: player_clock_ready=False all run,
# 0 pushes, and no M1 log to diagnose it). The tee subshell ignores SIGINT so
# it survives Ctrl-C and still records M1's clean-teardown output; python stays
# the foreground process and receives the signal for graceful shutdown.
exec uv run python -m stream_orchestrator \
  > >(trap '' INT; tee -a "$ROOT/logs/live-run/avatar.log") 2>&1
