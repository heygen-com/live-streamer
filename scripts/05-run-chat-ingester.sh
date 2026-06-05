#!/usr/bin/env bash
set -euo pipefail

# Module 4: Twitch chat ingester (chat-boss mode).
#
# Reads Twitch chat over secure IRC, filters to GitHub repo URLs,
# pre-bakes a host-voice ack via Anthropic Haiku, and writes each
# request to state/chat_queue.sqlite. The showrunner (Module 2) reads
# that queue between scenes — when a request is pending, the avatar
# acknowledges the chatter and navigates to their repo before resuming
# the autonomous show.
#
# This is OPTIONAL. The show runs fully autonomously without it; start
# this only when you want viewers to drive the repo selection.
#
# Run AFTER 02 (avatar) and alongside 03 (showrunner). Order doesn't
# strictly matter — the showrunner tolerates the queue DB not existing
# yet, and this ingester creates it on first message.
#
# ── Required environment (set these before running) ──────────────────
#   TWITCH_BOT_TOKEN   OAuth token with chat:read scope. Get one at
#                      https://twitchtokengenerator.com (pick "Bot Chat
#                      Token"). Format "oauth:xxxx" or bare "xxxx".
#   TWITCH_BOT_NICK    The bot account's Twitch username (lowercase).
#   TWITCH_CHANNEL     The channel to join (your stream), no '#'.
#   ANTHROPIC_API_KEY  Same key the showrunner uses (for the Haiku ack).
#
# ── Optional ──────────────────────────────────────────────────────────
#   CHAT_QUEUE_DB        Override queue path (default state/chat_queue.sqlite)
#   CHAT_QUEUE_CAP       Max pending requests (default 20)
#   CHAT_BLOCKLIST_FILE  Path to newline-delimited blocked repo substrings
#   ACK_LLM_MODEL        Haiku model override

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Auto-source the repo-root .env (the single canonical secrets file) so the
# operator doesn't have to remember to source it. Falls back to the legacy
# chat_ingester/.env if a root .env isn't present. Parent-shell vars win — the
# .env is a fallback, not an override.
for _envf in "$ROOT/.env" "$ROOT/chat_ingester/.env"; do
  if [ -f "$_envf" ]; then
    # `set -a` (allexport) so sourced vars are EXPORTED to the python child, not
    # just set as bash-locals. Without it a .env using bare `KEY=value` passes
    # the in-script check but never reaches `exec uv run python`, so the ingester
    # dies with "missing required env" (2026-06-04). Robust to EITHER style.
    set -a
    # shellcheck disable=SC1091
    source "$_envf"
    set +a
    break
  fi
done

missing=()
[ -z "${TWITCH_BOT_TOKEN:-}" ] && missing+=("TWITCH_BOT_TOKEN")
[ -z "${TWITCH_BOT_NICK:-}" ]  && missing+=("TWITCH_BOT_NICK")
[ -z "${TWITCH_CHANNEL:-}" ]   && missing+=("TWITCH_CHANNEL")
if [ "${#missing[@]}" -gt 0 ]; then
  echo "Missing required env: ${missing[*]}" >&2
  echo "" >&2
  echo "Example:" >&2
  echo "  export TWITCH_BOT_TOKEN='oauth:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'" >&2
  echo "  export TWITCH_BOT_NICK='myreviewbot'" >&2
  echo "  export TWITCH_CHANNEL='yourchannelname'" >&2
  echo "  scripts/05-run-chat-ingester.sh" >&2
  exit 2
fi

CHAT_QUEUE_DB="${CHAT_QUEUE_DB:-$ROOT/state/chat_queue.sqlite}"
CHAT_QUEUE_CAP="${CHAT_QUEUE_CAP:-20}"

mkdir -p "$ROOT/state"

cat <<EOF
Starting Module 4: Twitch chat ingester (chat-boss mode).

  Channel:    #${TWITCH_CHANNEL}
  Bot nick:   ${TWITCH_BOT_NICK}
  Queue DB:   ${CHAT_QUEUE_DB}
  Queue cap:  ${CHAT_QUEUE_CAP} pending
  Access:     open to all chatters (v1)

Drop a GitHub repo URL in chat to queue it. The avatar will acknowledge
the chatter and navigate to the repo on its next scene.

Stop with Ctrl-C.
EOF

cd "$ROOT/chat_ingester"
export CHAT_QUEUE_DB CHAT_QUEUE_CAP
exec uv run python -m chat_ingester
