#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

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
