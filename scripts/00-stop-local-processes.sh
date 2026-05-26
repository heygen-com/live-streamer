#!/usr/bin/env bash
set -euo pipefail

cat <<'EOF'
Sending SIGTERM to local live-streamer processes:
  - browser command lab
  - autonomous showrunner loop
  - stream orchestrator

Prefer Ctrl-C in each terminal for normal shutdown. Use this when cleaning up stuck local processes.
EOF

pkill -TERM -f "python -m tools.browser_command_lab" 2>/dev/null || true
pkill -TERM -f "python -m tools.run_autonomous_loop" 2>/dev/null || true
pkill -TERM -f "python -m stream_orchestrator" 2>/dev/null || true
