#!/usr/bin/env bash
#
# Browser-profile cache cleanup.
#
# Safely clears the heaviest Chrome cache subdirectories under
# .browser-profile/ WITHOUT destroying login state (cookies, autofill,
# saved passwords). Designed for weekly use on a 24/7 stream.
#
# Why this matters for 7-day operation:
#   - .browser-profile/ was 4.2 GB on day-0 of dev. Chromium caches every
#     fetched page, every favicon, every code-loaded resource. Over 7
#     days expect 10-20 GB without intervention.
#   - When the SSD fills, EVERY service fails (M1 logs can't write,
#     SQLite returns DISK FULL, Chrome itself can't cache more pages).
#     The disk-watchdog will alert ~12 hours before this happens.
#   - Clearing cache subdirs preserves login state in `Cookies` /
#     `Web Data` / `Login Data` so the next showrunner start doesn't
#     have to re-login to GitHub etc.
#
# What this script does (safe ops only):
#   1. Refuses to run if the showrunner is currently using the profile
#      (Chrome holds a "SingletonLock" file when active).
#   2. Removes Chrome's most-cacheable subdirectories — `Cache`,
#      `Code Cache`, `GPUCache`, `ServiceWorker`, `IndexedDB`, etc.
#   3. Compacts the profile by VACUUMing the SQLite-backed History DB
#      if `sqlite3` is available (safe — VACUUM is read-then-rewrite).
#   4. Reports before/after disk usage.
#
# What it does NOT touch (preserves login state):
#   - Cookies / Cookies-journal — your GitHub login cookie
#   - Login Data / Login Data-journal — saved passwords
#   - Web Data / Web Data-journal — autofill, search engine settings
#   - Preferences — Chrome's user prefs (homepage, language, etc.)
#   - History — browsing history (vacuumed but not deleted)
#
# Usage:
#   1. Stop the showrunner FIRST (or this script will refuse):
#        launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
#   2. Run:
#        scripts/clean-browser-profile.sh
#   3. Restart the showrunner:
#        launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
#
# Or set up as a weekly cron (runs Sunday 4 AM local time):
#   0 4 * * 0 launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist && \
#             sleep 10 && \
#             /Users/<you>/Desktop/live-streamer/scripts/clean-browser-profile.sh && \
#             launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
#
# Why not auto-clean on every showrunner restart? Two reasons:
#   - Restart cycle becomes lossier (recent caches gone every restart).
#   - Operator should consciously choose when to wipe — too eager =
#     viewers see Chrome reload login flows mid-stream.
#
# Safety: every `rm -rf` below uses absolute paths bounded to the
# resolved .browser-profile root. No user input is interpolated into
# a path. set -euo pipefail ensures we stop on the first error.

set -euo pipefail

# ─── Resolve repo root + profile ──────────────────────────────────

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE="${SHOWRUNNER_BROWSER_USER_DATA_DIR:-$ROOT/.browser-profile}"

if [[ ! -d "$PROFILE" ]]; then
  echo "Profile not found at $PROFILE — nothing to clean."
  exit 0
fi

# Resolve once and PIN — every rm below uses this absolute path so an
# accidental cd or env-var override can't redirect us elsewhere.
PROFILE="$(cd "$PROFILE" && pwd)"
echo "Cleaning browser profile: $PROFILE"

# ─── Safety: refuse if showrunner is actively using the profile ──

# Chrome writes a SingletonLock when active. If we yank caches mid-flight
# the showrunner crashes — annoying but not catastrophic. Just refuse.
if [[ -e "$PROFILE/SingletonLock" ]]; then
  echo ""
  echo "ERROR: profile is in use (SingletonLock exists)."
  echo "Stop the showrunner first:"
  echo "  launchctl bootout gui/\$(id -u) \\"
  echo "    ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist"
  echo ""
  echo "Or, if you're sure no Chrome is running, manually:"
  echo "  rm \"$PROFILE/SingletonLock\""
  exit 1
fi

# ─── Measure before ──────────────────────────────────────────────

before_h="$(du -sh "$PROFILE" 2>/dev/null | awk '{print $1}')"
before_b="$(du -sk "$PROFILE" 2>/dev/null | awk '{print $1}')"  # KB

echo "Before:  $before_h"

# ─── Cache subdirs to wipe ────────────────────────────────────────
#
# Each entry is a path RELATIVE to the profile root. Chrome creates
# these per-profile-folder under Default/ (single-profile case) AND
# inside numbered Profile N/ folders if you have multiple Chrome
# profiles in the same user-data-dir.
#
# Source: https://chromium.googlesource.com/chromium/src/+/refs/heads/main/chrome/common/chrome_constants.cc
# Cross-referenced with the actual contents of a 4 GB .browser-profile
# in this repo (Default/Cache was 2.1 GB of it).
#
# These are SAFE to delete — Chrome re-creates them as needed and the
# cost is one extra fetch of any page the user revisits.

CACHE_DIRS=(
  "Default/Cache"
  "Default/Code Cache"
  "Default/GPUCache"
  "Default/ShaderCache"
  "Default/Service Worker"
  "Default/Service Worker/CacheStorage"
  "Default/IndexedDB"
  "Default/blob_storage"
  "Default/Application Cache"
  "Default/File System"
  "GraphiteDawnCache"
  "GrShaderCache"
  "ShaderCache"
  "DawnCache"
)

# Same dirs for any additional profile slots (Profile 1, 2, …). Most
# installs only have Default/ but we handle both.
extra_profiles="$(find "$PROFILE" -maxdepth 1 -type d -name "Profile *" 2>/dev/null || true)"
if [[ -n "$extra_profiles" ]]; then
  while IFS= read -r profile_dir; do
    pname="$(basename "$profile_dir")"
    CACHE_DIRS+=(
      "$pname/Cache"
      "$pname/Code Cache"
      "$pname/GPUCache"
      "$pname/Service Worker"
      "$pname/IndexedDB"
      "$pname/blob_storage"
    )
  done <<< "$extra_profiles"
fi

# ─── Wipe ─────────────────────────────────────────────────────────

cleaned=0
for rel in "${CACHE_DIRS[@]}"; do
  target="$PROFILE/$rel"
  # Bounds check: refuse to touch anything outside PROFILE. With
  # set -euo pipefail and the pinned PROFILE this should be impossible,
  # but cheap belt-and-suspenders.
  case "$target" in
    "$PROFILE"/*)
      if [[ -e "$target" ]]; then
        size_h="$(du -sh "$target" 2>/dev/null | awk '{print $1}' || echo '?')"
        echo "  - rm $rel  ($size_h)"
        rm -rf "$target"
        cleaned=$((cleaned + 1))
      fi
      ;;
    *)
      echo "  ! refusing to touch '$target' (outside profile)"
      ;;
  esac
done

# ─── VACUUM SQLite databases (optional) ──────────────────────────
#
# Chrome stores History / Favicons / Top Sites / Web Data in SQLite.
# These accumulate dead tuples; VACUUM rewrites the file shrunken.
# Skipped if sqlite3 isn't on PATH (e.g., Docker minimal image) —
# manual op, not load-bearing.

if command -v sqlite3 >/dev/null 2>&1; then
  for db in \
    "Default/History" \
    "Default/Favicons" \
    "Default/Top Sites" \
    "Default/Web Data"
  do
    target="$PROFILE/$db"
    if [[ -f "$target" ]]; then
      before_db_h="$(du -sh "$target" 2>/dev/null | awk '{print $1}')"
      # Suppress sqlite3 stderr; if the DB is corrupt, just skip.
      if sqlite3 "$target" "VACUUM;" 2>/dev/null; then
        after_db_h="$(du -sh "$target" 2>/dev/null | awk '{print $1}')"
        if [[ "$before_db_h" != "$after_db_h" ]]; then
          echo "  - VACUUMed $db  ($before_db_h → $after_db_h)"
        fi
      fi
    fi
  done
else
  echo "  (sqlite3 not on PATH — skipping VACUUM step)"
fi

# ─── Measure after + summary ─────────────────────────────────────

after_h="$(du -sh "$PROFILE" 2>/dev/null | awk '{print $1}')"
after_b="$(du -sk "$PROFILE" 2>/dev/null | awk '{print $1}')"
freed_kb=$((before_b - after_b))
if (( freed_kb >= 1024 )); then
  freed="$((freed_kb / 1024)) MB"
else
  freed="${freed_kb} KB"
fi

echo ""
echo "Profile cleanup complete."
echo "  Before:  $before_h"
echo "  After:   $after_h"
echo "  Freed:   $freed"
echo "  Cleaned: $cleaned subdirectory entries"
echo ""
echo "Restart the showrunner to resume the show:"
echo "  launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist"
