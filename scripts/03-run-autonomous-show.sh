#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE_DIR="${SHOWRUNNER_BROWSER_USER_DATA_DIR:-"$ROOT/.browser-profile"}"
MAX_SCENES="${SHOWRUNNER_MAX_SCENES:-3}"
TIMEOUT_SEC="${SHOWRUNNER_TIMEOUT_SEC:-600}"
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

cat <<EOF
Starting autonomous browser show.

Profile:           $PROFILE_DIR
Max scenes:        $MAX_SCENES
Timeout:           ${TIMEOUT_SEC}s
In flight:         $MAX_IN_FLIGHT_SCENES
Public interactive hosts: ${PUBLIC_INTERACTIVE_HOSTS:-<none>}
Lock to host:      ${LOCK_TO_HOST:-<none>}
Chat queue DB:     ${CHAT_QUEUE_DB:-<disabled>}

For a long run:
  SHOWRUNNER_MAX_SCENES=0 SHOWRUNNER_TIMEOUT_SEC=0 scripts/03-run-autonomous-show.sh
EOF

cd "$ROOT/showrunner"
exec uv run python -m tools.run_autonomous_loop \
  --real-llm \
  --headed \
  --fullscreen \
  --layout-preset obs-1080p \
  --autonomy-mode curious \
  --max-scenes "$MAX_SCENES" \
  --timeout-sec "$TIMEOUT_SEC" \
  --heygen-push-below-sec "${HEYGEN_PUSH_BELOW_SEC:-55}" \
  --push-poll-interval-sec "${PUSH_POLL_INTERVAL_SEC:-0.5}" \
  --max-in-flight-scenes "$MAX_IN_FLIGHT_SCENES" \
  --scout-navigation-mode "${SCOUT_NAVIGATION_MODE:-shadow_preflight}" \
  --browser-channel "${SHOWRUNNER_BROWSER_CHANNEL:-auto}" \
  --browser-user-data-dir "$PROFILE_DIR" \
  --public-interactive-hosts "$PUBLIC_INTERACTIVE_HOSTS" \
  --lock-to-host "$LOCK_TO_HOST" \
  --chat-queue-db "$CHAT_QUEUE_DB" \
  "$@"
