#!/usr/bin/env bash
set -euo pipefail

cat <<'EOF'
Sending SIGTERM to local live-streamer processes:
  - browser command lab
  - autonomous showrunner loop
  - stream orchestrator
  - chat ingester
  - headed Chrome against .browser-profile

Prefer Ctrl-C in each terminal for normal shutdown. Use this when cleaning up stuck local processes.
EOF

pkill -TERM -f "python -m tools.browser_command_lab" 2>/dev/null || true
pkill -TERM -f "python -m tools.run_autonomous_loop" 2>/dev/null || true
pkill -TERM -f "python -m stream_orchestrator" 2>/dev/null || true
pkill -TERM -f "python -m chat_ingester" 2>/dev/null || true
# Headed Chrome that the showrunner launched via Playwright. Matches
# any process whose command line includes `.browser-profile` (the
# user-data-dir flag). Leaves the user's normal Chrome alone.
pkill -TERM -f "\.browser-profile" 2>/dev/null || true
