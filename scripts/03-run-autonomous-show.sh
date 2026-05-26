#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE_DIR="${SHOWRUNNER_BROWSER_USER_DATA_DIR:-"$ROOT/.browser-profile"}"
MAX_SCENES="${SHOWRUNNER_MAX_SCENES:-3}"
TIMEOUT_SEC="${SHOWRUNNER_TIMEOUT_SEC:-600}"
MAX_IN_FLIGHT_SCENES="${MAX_IN_FLIGHT_SCENES:-${SHOWRUNNER_MAX_IN_FLIGHT_SCENES:-2}}"

cat <<EOF
Starting autonomous browser show.

Profile:    $PROFILE_DIR
Max scenes: $MAX_SCENES
Timeout:    ${TIMEOUT_SEC}s
In flight:  $MAX_IN_FLIGHT_SCENES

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
  --heygen-push-below-sec "${HEYGEN_PUSH_BELOW_SEC:-30}" \
  --push-poll-interval-sec "${PUSH_POLL_INTERVAL_SEC:-0.5}" \
  --max-in-flight-scenes "$MAX_IN_FLIGHT_SCENES" \
  --scout-navigation-mode "${SCOUT_NAVIGATION_MODE:-shadow_preflight}" \
  --browser-user-data-dir "$PROFILE_DIR" \
  "$@"
