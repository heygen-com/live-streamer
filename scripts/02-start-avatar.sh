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
exec uv run python -m stream_orchestrator
