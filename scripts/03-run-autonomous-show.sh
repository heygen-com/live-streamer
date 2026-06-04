#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE_DIR="${SHOWRUNNER_BROWSER_USER_DATA_DIR:-"$ROOT/.browser-profile"}"
MAX_SCENES="${SHOWRUNNER_MAX_SCENES:-3}"
TIMEOUT_SEC="${SHOWRUNNER_TIMEOUT_SEC:-600}"
# 2026-06-04: raised 2->3. At 2, the pusher fills both slots then must wait
# ~40s for a scene to finish being spoken before it can push again (worse at
# 0.95x render) -> structural ~40s feed gaps with ~zero margin. f11129 ran on
# that cliff edge for 40min, then one ~57s planning cycle outran the buffer ->
# emitter starved (no text -> no chunks) -> freeze -> watchdog rotated. 3 slots
# deepen the buffer (~60s) and let it push ~every 20s instead of in 2-then-wait
# bursts. (Code default is already 3; this script was the only override to 2.)
MAX_IN_FLIGHT_SCENES="${MAX_IN_FLIGHT_SCENES:-${SHOWRUNNER_MAX_IN_FLIGHT_SCENES:-3}}"
# 3c: public demo/homepage hosts opted into benign onboarding clicks
# (NEXT / GOT IT / CLOSE / DON'T SHOW AGAIN / etc.). Default includes
# the test demo so the next live run can actually inspect the demo
# behind its onboarding modal. Add more hosts comma-separated to allow
# the avatar to dismiss onboarding on other public demo/homepage pages.
# Empty string disables the allowlist (clicks remain GREEN-only).
PUBLIC_INTERACTIVE_HOSTS="${SHOWRUNNER_PUBLIC_INTERACTIVE_HOSTS:-understand-anything.com}"
# 3d-1: hard host lock for v1. The show is narrowed to GitHub-only
# roasting; the avatar cannot navigate, google_search, or new_tab
# outside the listed hosts. Empty string disables the lock (legacy /
# multi-site dev). Independent of PUBLIC_INTERACTIVE_HOSTS — the lock
# controls WHERE the avatar can be; that allowlist controls what
# clicks are allowed on YELLOW pages within the lock.
LOCK_TO_HOST="${SHOWRUNNER_LOCK_TO_HOST:-github.com}"
# Plan 5 chat-boss: the showrunner consumes pending rows from this
# SQLite queue between scenes. Chat-submitted repos take priority over
# autonomous wandering. Empty disables (autonomous-only). Default
# matches the chat ingester's default in scripts/05-run-chat-ingester.sh.
CHAT_QUEUE_DB="${CHAT_QUEUE_DB:-$ROOT/state/chat_queue.sqlite}"

# Auto-spawn chat ingester in the background so viewer-submitted repos
# work without the operator having to start a second terminal. Skip if:
#  - SKIP_CHAT_INGESTER=1 is set (manual control for debugging)
#  - The chat ingester is already running (avoid double-spawn)
#  - Twitch credentials aren't configured in chat_ingester/.env (no point)
#
# We use a background job + EXIT trap rather than launchctl because macOS
# TCC blocks launchd from accessing ~/Desktop without Full Disk Access.
# When this script ends (Ctrl-C or natural completion), the trap kills
# the chat ingester too. Logs go to logs/chat-ingester.log.
CHAT_INGESTER_PID=""
CHAT_INGESTER_LOG="$ROOT/logs/chat-ingester.log"
if [ "${SKIP_CHAT_INGESTER:-0}" != "1" ]; then
  if pgrep -f "chat_ingester" >/dev/null 2>&1; then
    echo "Chat ingester already running (PID $(pgrep -f chat_ingester | head -1)); skipping spawn." >&2
  elif [ ! -f "$ROOT/chat_ingester/.env" ]; then
    echo "No chat_ingester/.env — skipping chat ingester spawn. Set TWITCH_BOT_TOKEN etc to enable." >&2
  else
    mkdir -p "$ROOT/logs"
    echo "Starting chat ingester in background (log: $CHAT_INGESTER_LOG)..." >&2
    "$ROOT/scripts/05-run-chat-ingester.sh" >>"$CHAT_INGESTER_LOG" 2>&1 &
    CHAT_INGESTER_PID=$!
    echo "Chat ingester PID: $CHAT_INGESTER_PID" >&2
    # Clean shutdown: when this script exits (any reason), stop the
    # chat ingester too. Without this it lingers as an orphan.
    trap 'if [ -n "$CHAT_INGESTER_PID" ]; then kill "$CHAT_INGESTER_PID" 2>/dev/null || true; fi' EXIT INT TERM
  fi
fi

cat <<EOF
Starting autonomous browser show.

Profile:           $PROFILE_DIR
Max scenes:        $MAX_SCENES
Timeout:           ${TIMEOUT_SEC}s
In flight:         $MAX_IN_FLIGHT_SCENES
Public interactive hosts: ${PUBLIC_INTERACTIVE_HOSTS:-<none>}
Lock to host:      ${LOCK_TO_HOST:-<none>}
Chat queue DB:     ${CHAT_QUEUE_DB:-<disabled>}
Chat ingester:     ${CHAT_INGESTER_PID:+running (PID $CHAT_INGESTER_PID, log $CHAT_INGESTER_LOG)}${CHAT_INGESTER_PID:-not spawned}

For a long run:
  SHOWRUNNER_MAX_SCENES=0 SHOWRUNNER_TIMEOUT_SEC=0 scripts/03-run-autonomous-show.sh
EOF

cd "$ROOT/showrunner"
# Note: changed from `exec` to direct invocation so the EXIT trap above
# fires when the autonomous loop exits (exec would replace this shell
# and the trap would never run, leaving chat_ingester as an orphan).
uv run python -m tools.run_autonomous_loop \
  --real-llm \
  --headed \
  --fullscreen \
  --layout-preset obs-1080p \
  --autonomy-mode curious \
  --max-scenes "$MAX_SCENES" \
  --timeout-sec "$TIMEOUT_SEC" \
  --heygen-push-below-sec "${HEYGEN_PUSH_BELOW_SEC:-20}" \
  --heygen-push-above-sec "${HEYGEN_PUSH_ABOVE_SEC:-35}" \
  --push-poll-interval-sec "${PUSH_POLL_INTERVAL_SEC:-0.5}" \
  --max-in-flight-scenes "$MAX_IN_FLIGHT_SCENES" \
  --scout-navigation-mode "${SCOUT_NAVIGATION_MODE:-shadow_preflight}" \
  --browser-channel "${SHOWRUNNER_BROWSER_CHANNEL:-auto}" \
  --browser-user-data-dir "$PROFILE_DIR" \
  --public-interactive-hosts "$PUBLIC_INTERACTIVE_HOSTS" \
  --lock-to-host "$LOCK_TO_HOST" \
  --chat-queue-db "$CHAT_QUEUE_DB" \
  "$@"
