#!/usr/bin/env bash
# restart-stack.sh — (re)start the entire live-streamer stack, M1 first.
#
# One code path serves BOTH:
#   • first / manual start  — bootstraps each launchd job (when not loaded)
#   • periodic rotation      — bootout (graceful SIGTERM, so M1 cancels its
#                              HeyGen session) then bootstrap a fresh one
#
# Ordering matters: the showrunner connects to M1 on 127.0.0.1:8765 and M1
# needs ~12 s to bind, so M1 comes up first and the dependents follow after a
# wait. Used manually AND driven by com.heygen.livestream.rotator.plist every
# ~50 min for a fresh session ahead of HeyGen's ~57-min session cap.
#
#   manual:  bash scripts/restart-stack.sh
#
# NOTE: deliberately NOT `set -e` — a single bootout/bootstrap failure must not
# abort the rest of the restart (we want every service attempted).
set -uo pipefail

UID_="$(id -u)"
DOMAIN="gui/${UID_}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LC=/bin/launchctl

# Teardown order: dependents first, M1 last (so M1 cancels its session cleanly
# after the showrunner has stopped pushing). Bringup order is the reverse.
DEPENDENTS=(showrunner obs_heartbeat chat_ingester disk_watchdog obs_window_keeper station_sampler slo_writer)

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') restart-stack: $*"; }

bootout_one() {
  local label="com.heygen.livestream.$1"
  if "$LC" bootout "${DOMAIN}/${label}" 2>/dev/null; then
    log "bootout ${label}"
  else
    log "bootout ${label} (was not loaded — ok)"
  fi
}

bootstrap_one() {
  local label="com.heygen.livestream.$1"
  local plist="${ROOT}/scripts/${label}.plist"
  if [ ! -f "$plist" ]; then
    log "MISSING plist ${plist} — SKIP"
    return
  fi
  if "$LC" bootstrap "${DOMAIN}" "$plist" 2>/dev/null; then
    log "bootstrap ${label}"
  else
    log "bootstrap FAILED ${label} (will retry next rotation)"
  fi
}

log "===== restart-stack BEGIN (domain=${DOMAIN}) ====="

# 0) Cause-tag this restart BEFORE killing anything. M1 reads + clears the
# flag on boot: flag present = planned rotation; absent (launchd respawn
# after a crash) = crash. Without this, a rotator restart, a crash-restart
# and a watchdog-forced rotation all look identical in the logs
# (docs/OBSERVABILITY_DESIGN.md §1.3). Callers with a more specific cause
# (operator, watchdog) set RESTART_CAUSE before invoking.
mkdir -p "${ROOT}/state"
printf '{"cause":"%s","at_utc":"%s"}\n' \
  "${RESTART_CAUSE:-planned_rotation}" \
  "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" > "${ROOT}/state/planned_restart.flag"

# 1) Graceful teardown of anything currently loaded.
for s in "${DEPENDENTS[@]}" m1; do bootout_one "$s"; done

log "waiting 10s for processes to exit + release 127.0.0.1:8765 ..."
sleep 10

# 2) Bring M1 up first; give it time to bind :8765 and start a fresh session.
bootstrap_one m1
log "waiting 20s for M1 to bind :8765 + begin session provisioning ..."
sleep 20

# 3) Bring up the dependents (showrunner connects to the now-ready M1).
for s in "${DEPENDENTS[@]}"; do bootstrap_one "$s"; done

# OBS's window-capture is re-pointed at the freshly-launched browser by the
# always-on obs_window_keeper agent (restarted just above): it re-checks every
# 15s and converges on the new/stable browser window. No one-shot here — the
# browser's window churns during launch, so a single early set can latch a
# transient window (observed live).

log "===== restart-stack DONE — services issued; session provisioning + first episode take ~1-2 min ====="
