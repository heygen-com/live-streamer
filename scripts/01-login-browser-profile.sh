#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE_DIR="${SHOWRUNNER_BROWSER_USER_DATA_DIR:-"$ROOT/.browser-profile"}"
PORT="${SHOWRUNNER_BROWSER_LAB_PORT:-8788}"
INITIAL_URL="${1:-https://google.com}"

mkdir -p "$PROFILE_DIR"

cat <<EOF
Starting login-capable browser lab.

Profile: $PROFILE_DIR
Lab UI:  http://127.0.0.1:$PORT/

Sign into the dedicated Google account in the headed Chrome window.
When finished, stop this process with Ctrl-C before running the autonomous show.
EOF

cd "$ROOT/showrunner"
export SHOWRUNNER_BROWSER_USER_DATA_DIR="$PROFILE_DIR"
exec uv run python -m tools.browser_command_lab \
  --port "$PORT" \
  --user-data-dir "$PROFILE_DIR" \
  --initial-url "$INITIAL_URL"
