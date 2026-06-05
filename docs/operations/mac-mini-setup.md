# Mac Mini Setup — 24/7 Twitch Show Operation

**Goal:** A Mac Mini (with monitor, keyboard, mouse attached) that boots, auto-logs into the operator account, starts M1 + showrunner + OBS heartbeat under launchd, runs the show on Twitch, and survives crashes / power outages / network blips for **7+ days unattended**.

This doc is a one-time setup checklist. Once everything below is in place, you can close your laptop and walk away.

---

## ⚠️ READ FIRST — three things that silently break a hands-off run (2026-06-04)

1. **Do NOT put the repo under `~/Desktop`.** macOS TCC blocks `launchd` from `exec`-ing scripts whose working directory is under `~/Desktop` (and `~/Documents`/`~/Downloads`) — the job crash-loops with **exit code 126** (`getcwd: Operation not permitted`). Clone to **`~/live-streamer`** instead, and make the plists' `WorkingDirectory` + `ProgramArguments` + DB/log paths point there. (Granting Full Disk Access to `/bin/bash` and `/usr/bin/python3` also works, but a macOS update can silently reset it — moving the repo is the durable fix.) **If `launchctl print … | grep 'last exit'` shows 126, this is why.**
2. **`.env` is gitignored — it does NOT come across `git pull`.** You must recreate the repo-root `.env` on this machine (see Step 3) — one file, read by all three components. A pulled checkout has zero API keys and won't start.
3. **Run the show on ONE machine only.** The HeyGen account is shared; two live `avatar-realtime` sessions on the same account contend and stall each other. Stop any run on your laptop before starting the Mac Mini soak. (OBS pairing is purely local — `127.0.0.1:4455` — so "same Apple/HeyGen account" doesn't affect the OBS side at all.)

---

## What you should already have

- Mac Mini (Apple Silicon or Intel — both work; plists pre-configured for Apple Silicon path)
- Monitor connected (the show needs a display to render the controlled Chromium window)
- Keyboard + mouse for initial setup (not needed during the run)
- Stable wired Ethernet (Wi-Fi works but adds a failure mode you don't want for 7 days)
- The `live-streamer` repo cloned to **`/Users/<you>/live-streamer`** (NOT under `~/Desktop` — see READ FIRST #1). Update the absolute paths in the three plists to match.
- OBS Studio installed (28+ for obs-websocket v5)
- HeyGen + Anthropic API keys, a **GitHub token** (see Step 3), Twitch stream key, optional Slack/Discord webhook URLs

---

## Step 1 — System Settings (one time, ~15 min)

Open **System Settings** and walk through these in order. Skip nothing — each item below has burned someone unattended.

### Users & Groups → Automatic login

Set automatic login to your user account. Without this:
- Mac reboots after a power outage → sits at login screen → LaunchAgents never start → show is offline indefinitely.

### Lock Screen → Require password

Set "Require password after screen saver begins" to **Never** (or the longest possible interval). Otherwise the lock screen captures focus from OBS and the show goes black.

### Battery / Energy Saver (or just "Battery" on newer macOS)

| Setting | Value | Why |
|---|---|---|
| Prevent automatic sleeping when display is off | ✅ ON | Avoids the system going to sleep mid-stream |
| Turn display off after | **Never** | OBS Display Capture goes black if the display sleeps |
| Wake for network access | ✅ ON | If something does sleep, network wakes it |
| Start up automatically after a power failure | ✅ ON | Mandatory for 7-day operation — power blip recovery |

### Desktop & Dock → Hot Corners

**Disable all four corners** if you have a cleaning person, a curious cat, or any reason a mouse could end up there overnight. A "Mission Control" trigger in the corner can hide your show from OBS.

### Displays

If you have multiple monitors, configure the show on the PRIMARY display only. Set the secondary to "Use as separate display" not "Mirror." OBS's Display Capture binds to a display index — moving the show mid-stream breaks the capture.

### Privacy & Security → Screen Recording

Grant Screen Recording permission to:
- OBS Studio (required — otherwise OBS captures black frames silently)
- Chromium (the controlled browser) — only if you plan to use OBS's Window Capture instead of Display Capture
- Terminal (if you ever want to screen-grab from a script)

⚠️ **Known macOS bug:** Screen Recording permission silently revokes after some OS updates. The `obs_heartbeat.py` script runs a periodic black-frame luminance check that catches this.

### Privacy & Security → Accessibility

Grant Accessibility to OBS Studio. Required for some scene-switching features and the obs-websocket socket.

### Notifications

Turn OFF notifications for: Slack, Discord, Mail, Calendar, Messages, etc. Anything that pops up on your screen will appear in the OBS Display Capture. Or — much better — switch the OBS scene to **Window Capture** of just the Chromium window, which is unaffected by other notifications. The OBS scene composition (per README) is a Window Capture + the M1 browser sources, not Display Capture.

### Time & Date

Set time zone correctly and enable automatic time-sync. The cost cap and ledger use UTC midnight as the daily reset boundary; an offset clock means resets happen at the wrong time.

---

## Step 2 — Install runtime dependencies (~10 min)

```bash
# uv (the Python project manager the showrunner uses)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Pillow + obsws-python for the OBS heartbeat — install into the EXACT
# interpreter the obs_heartbeat plist runs (hardcoded /usr/bin/python3).
# `pip3` is often a DIFFERENT (Homebrew) python; if you use it, the heartbeat
# imports fail at runtime (ModuleNotFoundError: obsws_python) and the OBS
# supervisor is dead-on-arrival — no crash-relaunch, no auto-Start-Streaming.
/usr/bin/python3 -m pip install --user obsws-python Pillow
/usr/bin/python3 -c 'import obsws_python, PIL; print("obs heartbeat deps OK")'

# Verify uv is on PATH
which uv     # should print /opt/homebrew/bin/uv or ~/.local/bin/uv
```

If `uv` isn't found, fix your shell PATH **before** the plists try to run — the plists use absolute PATH overrides but assume `uv` lives in one of the standard locations (`/opt/homebrew/bin`, `/usr/local/bin`, `~/.local/bin`). Update `EnvironmentVariables.PATH` in all three plists if it lives somewhere else.

Run the test suites once to confirm:

```bash
cd /Users/<you>/live-streamer/showrunner && uv run pytest -q
cd /Users/<you>/live-streamer/stream_orchestrator && uv run pytest -q
```

Both should be green.

---

## Step 3 — Configure HeyGen + Twitch + alerting (~15 min)

### API keys + tokens — recreate the repo-root `.env`

`.env` is **gitignored**, so a fresh `git pull`/`clone` has NONE of these — recreate **one file at the repo root** on this machine. All three components (M1, showrunner, chat_ingester) read this root `.env`:

```bash
cat > .env <<'ENV'
HEYGEN_API_KEY=...
ANTHROPIC_API_KEY=...
GITHUB_TOKEN=...
OBS_HEARTBEAT_PASSWORD=...    # MUST equal OBS → Tools → obs-websocket Server Password,
                             # or the heartbeat logs "failed to identify client" and
                             # egress runs UNMONITORED. (NOT "OBS_PASSWORD" — nothing reads that.)
TWITCH_BOT_TOKEN=oauth:...    # only needed for the chat ingester
TWITCH_BOT_NICK=...
TWITCH_CHANNEL=...
SHOWRUNNER_EPISODE_MODE=true
SHOWRUNNER_COST_DAILY_TOKEN_CAP=5000000
SLACK_WEBHOOK_URL=
DISCORD_WEBHOOK_URL=
ENV
chmod 600 .env
```

- **`HEYGEN_API_KEY` + `ANTHROPIC_API_KEY`** — required; nothing runs without both. The episode author defaults to `claude-opus-4-8` (do NOT set `SHOWRUNNER_EPISODE_TEMPERATURE` — Opus rejects `temperature` with a 400).
- **`GITHUB_TOKEN`** — strongly recommended for a multi-day run. It raises GitHub's anonymous limit (60/hr → 5000/hr) AND enables the deeper `SlopSource` repo pool. **Without it, the ~50 trending repos exhaust in hours** and the show drops to standby filler, and you sit much closer to the rate-limit pages the blocked-page sentinel guards against.
- **`OBS_PASSWORD`** — must equal the obs-websocket password you set in OBS (Step 3 below). Also goes in the obs_heartbeat plist as `OBS_HEARTBEAT_PASSWORD`.
- **webhooks** — wire at least one so the alerts (planner/browser failure, **blocked-page / rate-limit**, bootstrap) actually reach you during an unattended run. A WARNING in a log nobody is tailing is not hands-off.

### OBS Studio configuration

Open OBS → Settings:

| Settings tab | Field | Value |
|---|---|---|
| Stream | Service | Twitch |
| Stream | Server | Auto (Recommended) |
| Stream | Stream Key | (your Twitch stream key) |
| Output | Output Mode | Advanced |
| Output → Streaming | Encoder | Hardware (Apple) on Apple Silicon, x264 otherwise |
| Output → Streaming | Rate Control | CBR, 4500-6000 kbps |
| Output → Streaming | Keyframe Interval | 2 |
| Video | Base Canvas | 1920x1080 |
| Video | Output Scale | 1920x1080 |
| Video | FPS | 30 (or 60 if your encoder handles it) |
| **Advanced → Network** | **Automatically Reconnect** | **✅ ON, retry 2–5s** — this is your only automatic recovery from a Twitch RTMP drop. The obs_heartbeat only ALERTS on a frozen stream; it does NOT restart it, so without this an RTMP blip takes the show offline until someone notices. |
| Tools | obs-websocket | Enable, set a password (= `OBS_PASSWORD` / `OBS_HEARTBEAT_PASSWORD`), note the port (4455 default) |

### OBS scene composition

Create a scene with these sources, in this z-order (top = front):

1. **Browser Source** at `http://127.0.0.1:8765/captions` (1920x220, positioned lower-third) — the captions overlay
2. **Browser Source** at `http://127.0.0.1:8765/overlay/leaderboard` (1920x1080, transparent) — the leaderboard panel
3. **Browser Source** at `http://127.0.0.1:8765/overlay/queue` (1920x1080, transparent) — chat queue NOW ROASTING / UP NEXT
3b. **Browser Source** at `http://127.0.0.1:8765/overlay/score_stamp` (1920x1080, transparent) — slams the verdict card in on the spoken score (`?demo=72&repo=owner/name` previews it)
4. **Browser Source** at `http://127.0.0.1:8765/` (full canvas) — the avatar wrapper
5. **Window Capture** of the controlled Chromium window — the GitHub page the avatar is roasting

Bind the Window Capture by **window / owner name ("Google Chrome")**, NOT by an exact window title and NOT by PID. The controlled Chrome's title changes on every repo navigation (`<page title> - Google Chrome`), so an exact-title match silently drops the capture mid-run; a PID changes on restart. (If your OBS build only offers exact-title matching, launch the controlled browser with `--app` so the title stays stable.)

### Optional: Slack / Discord webhook

Create a webhook in your Slack or Discord workspace. Save the URL — you'll paste it into the plists.

---

## Step 4 — Install the launchd plists (~10 min)

Three plists live in `scripts/`:

```
scripts/com.heygen.livestream.m1.plist            ← starts FIRST
scripts/com.heygen.livestream.showrunner.plist
scripts/com.heygen.livestream.obs_heartbeat.plist
```

**Edit each one** — open in a text editor and rewrite the hardcoded `/Users/ularkimsanov/Desktop/live-streamer` paths to **`/Users/<you>/live-streamer`** (drop the `Desktop/` segment — see READ FIRST #1; leaving `Desktop` in the path is the #1 cause of the exit-126 crash-loop). Fix every occurrence: `WorkingDirectory`, `ProgramArguments`, `StandardOutPath`/`StandardErrorPath`, `VERDICTS_DB`, `CHAT_QUEUE_DB`. Also:

- In the **showrunner** plist: set `SLACK_WEBHOOK_URL` or `DISCORD_WEBHOOK_URL` (so blocked-page / failure alerts reach you), confirm `SHOWRUNNER_COST_DAILY_TOKEN_CAP` matches your Anthropic budget, uncomment `CHAT_QUEUE_DB` only if you'll run the chat ingester. Opus is the default author — leave `SHOWRUNNER_EPISODE_MODEL` unset.
- In the **obs_heartbeat** plist: set `OBS_HEARTBEAT_PASSWORD` (= the obs-websocket password) AND `OBS_HEARTBEAT_SCENE_NAME` to the **exact** OBS scene name. A scene-name mismatch silently disables the black-frame check (the heartbeat logs `None` luminance instead of numbers).

First, boot out the dead chat-ingester job if it's loaded (it crash-loops at exit 126 and is not part of the show):

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.chat_ingester.plist 2>/dev/null
rm -f ~/Library/LaunchAgents/com.heygen.livestream.chat_ingester.plist
```

Copy them to `~/Library/LaunchAgents/`:

```bash
mkdir -p ~/Library/LaunchAgents
cp scripts/com.heygen.livestream.m1.plist            ~/Library/LaunchAgents/
cp scripts/com.heygen.livestream.showrunner.plist    ~/Library/LaunchAgents/
cp scripts/com.heygen.livestream.obs_heartbeat.plist ~/Library/LaunchAgents/
```

Bootstrap them into launchd (start in this order — M1 first since the others depend on it):

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.m1.plist
sleep 20   # let M1 finish the HeyGen session create

launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
sleep 5

launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.obs_heartbeat.plist
```

Verify they're running:

```bash
launchctl list | grep heygen.livestream
# Expected output: PID + 0 (last exit status) for each Label
```

Inspect any one in detail:

```bash
launchctl print gui/$(id -u)/com.heygen.livestream.showrunner
```

Look for `state = running` and a recent `last exit status = 0`.

---

## Step 5 — Start OBS streaming

OBS doesn't auto-start its STREAMING button when the app launches — only the obs-websocket heartbeat triggers it. So either:

1. Click **Start Streaming** in OBS manually the first time, OR
2. Set `OBS_HEARTBEAT_AUTO_START_STREAM=1` in the obs_heartbeat plist (default) — the heartbeat will call StartStream every poll cycle.

To make OBS itself auto-start at login:

System Settings → **General → Login Items** → add OBS.app to the "Open at Login" list.

---

## Step 6 — Operating commands (cheat sheet)

### Common operations

```bash
# Restart a service after editing its plist (kickstart -k = kill + restart):
launchctl kickstart -k gui/$(id -u)/com.heygen.livestream.showrunner

# View live logs:
tail -F ~/Library/Logs/heygen-stream-m1.stderr.log
tail -F ~/Library/Logs/heygen-stream-showrunner.stderr.log
tail -F ~/Library/Logs/heygen-stream-obs-heartbeat.stderr.log

# Stop everything (for maintenance):
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.obs_heartbeat.plist
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.m1.plist

# Restart everything (after maintenance):
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.m1.plist
sleep 20
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.obs_heartbeat.plist
```

### Live introspection

| What you want to see | URL or command |
|---|---|
| The avatar (what OBS captures) | http://127.0.0.1:8765/ |
| Captions | http://127.0.0.1:8765/captions |
| Activity / cue feedback | http://127.0.0.1:8765/activity |
| Operator debug page | http://127.0.0.1:8765/debug |
| Leaderboard overlay | http://127.0.0.1:8765/overlay/leaderboard |
| Chat queue overlay | http://127.0.0.1:8765/overlay/queue |
| Health snapshot (JSON) | http://127.0.0.1:8765/healthz |
| HeyGen session + recent pushes | http://127.0.0.1:8765/debug/state |

### Real-time analysis one-liners (point Claude Code here, or run them yourself)

The show writes structured logs you can analyze LIVE while it runs. `RUN=~/live-streamer/logs/live-run`.

```bash
# Roast quality — curses/scene + scores + does any scene END on praise (the fair-tone tell)?
python3 - "$RUN/show_conversation.jsonl" <<'PY'
import json,re,sys
n=[json.loads(l)["narration"] for l in open(sys.argv[1])
   if (d:=json.loads(l)).get("type")=="scene_spoken" and d.get("narration")]
cw=re.compile(r'\b(fuck\w*|shit\w*|damn\w*|hell|bullshit|ass|asshole|crap\w*|piss\w*)\b',re.I)
c=sum(len(cw.findall(x)) for x in n)
sc=[int(m) for x in n for m in re.findall(r'\b(\d{1,3})\s*(?:/|out of)\s*100\b',x) if int(m)<=100]
print(f"scenes={len(n)} curses={c} ({c/max(len(n),1):.2f}/scene) scores={sorted(sc)}")
PY

# Health / reliability signals
grep -c episode.page_blocked      "$RUN/showrunner.log"   # rate-limit/Cloudflare hits (should be ~0)
grep -c browser_failure_alarm     "$RUN/showrunner.log"   # cue-targeting misses (alert-only, cosmetic)
grep -c curse_density_low         "$RUN/showrunner.log"   # episodes under 4 curses
grep -oE 'in_flight=[0-9]+' "$RUN/showrunner.log" | grep -oE '[0-9]+' | sort -n | tail -1  # max in-flight (balloon=bad)

# Dead-air check: fraction of player samples with a near-empty decode buffer
python3 -c "import json;b=[d.get('buffer_ahead_sec') for d in map(json.loads,open('$RUN/media.jsonl')) if isinstance(d.get('buffer_ahead_sec'),(int,float))];print(f'near-empty(<0.2s)={sum(x<0.2 for x in b)}/{len(b)}')"
```

These are exactly the checks used to validate the persona + reliability work — a Claude Code on this box can run them on demand or on a loop.

---

## Step 7 — Periodic maintenance (7-day-run essentials)

These are the ops tasks that DON'T have a plist + need human attention or a cron. **Set up cron jobs for the first three.**

### Log archive rotation

M1's `02-start-avatar.sh` archives `logs/live-run/` to `logs/live-run-archived-<timestamp>/` on every startup. Over 7 days of restart cycles this pile grows.

Cron entry to delete archives older than 3 days:

```bash
# Add to your crontab (crontab -e):
0 4 * * * find /Users/<you>/live-streamer/logs -maxdepth 1 -type d -name 'live-run-archived-*' -mtime +3 -exec rm -rf {} +
```

### launchd stderr/stdout log rotation

The `~/Library/Logs/heygen-stream-*.stderr.log` files grow unboundedly. macOS does NOT rotate them.

```bash
# Add to your crontab — truncate at midnight if larger than 100 MB:
0 0 * * * find ~/Library/Logs -name 'heygen-stream-*.log' -size +100M -exec truncate -s 0 {} \;
```

### Browser profile bloat

The `.browser-profile/` Chrome user-data-dir caches every page visited. After 7 days it can hit 10-20 GB.

**Manual cleanup** (run weekly):

```bash
# Stop showrunner BEFORE clearing the profile (otherwise Chrome holds locks):
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
# Delete the heaviest caches but KEEP login state (cookies, autofill):
rm -rf /Users/<you>/live-streamer/.browser-profile/Default/{Cache,Code\ Cache,GPUCache,Service\ Worker,Application\ Cache,IndexedDB,blob_storage}
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.heygen.livestream.showrunner.plist
```

Alternative: configure the showrunner to use a `--browser-user-data-dir /tmp/...` path and let `/tmp` get cleaned on reboot. Loses login state every reboot.

### Disk-space monitor (cheap belt-and-suspenders)

Add to crontab — alert if free disk drops below 5 GB:

```bash
*/30 * * * * df -g / | awk 'NR==2 {if ($4 < 5) print "LOW DISK: " $4 "G free"}' | head -1 | xargs -I{} osascript -e 'display notification "{}" with title "Stream Disk Alert"'
```

(Replace with a Slack webhook ping if you'd rather know remotely.)

### HeyGen session — does it stay up?

**Corrected 2026-06-04 (the old "rotates every hour" note was wrong).** There is **no enforced session cap** — `max_session_time_sec=3600` in `config.toml` is dead data (proactive rotation was a cancelled Phase 2; `rotation_lead_sec` is commented "Legacy … Unused"). M1 holds **ONE** HeyGen session alive for days; it only opens a new one when HeyGen server-kills the current one or it crashes. The supervisor's recovery loop re-opens, re-anchors, clears the producer queue, and the word_tracker resets — and crucially **memory survives** (verdicts.sqlite is repo-keyed and decoupled from the stream_id), so a session swap loses at most one in-flight episode, never the roast history.

So a multi-day run is a single long session plus the occasional server-driven recovery — not 168 scheduled rotations. The feed gate is media-time and self-bounding, so lag does **not** accumulate over the session's life (verified: buffer health is flat-to-improving across a long run). Don't add rotation; it would be machinery for a problem that isn't happening.

---

## Step 8 — Verify with a 4-hour dress rehearsal

Before walking away for 7 days, **run a 4-hour soak with you in the room.** This catches issues that don't show up in unit tests.

What to watch for:
- Avatar speaks continuously without long silences (>30s)
- The visible Chromium window doesn't crash
- OBS keeps streaming (bytes_sent counter in OBS's status bar keeps incrementing)
- The leaderboard overlay updates after each episode
- Slack/Discord webhook ALWAYS fires on test alarm (trigger one manually by `kill -9` the showrunner — launchd should restart it within 30s and notify)
- Disk free stays > 5 GB
- CPU stays under 80% sustained
- The chat queue (if running) accepts submissions and roasts them

Then run these **two chaos tests** — they prove the recovery paths that matter most and that a unit test cannot:

1. **OBS crash recovery:** `pkill -x OBS`. Within ~2 heartbeat ticks (~20s) the obs_heartbeat should relaunch OBS and re-Start-Streaming. If it doesn't, the `obsws-python` install (Step 2) didn't land in `/usr/bin/python3`, or `OBS_HEARTBEAT_PASSWORD`/`OBS_HEARTBEAT_SCENE_NAME` are wrong.
2. **Full power-blip recovery:** `sudo reboot`, then **do nothing**. The machine should auto-login → launchd respawns M1 + showrunner + obs_heartbeat → OBS auto-opens (Login Items) → the stream is live again in ~90s. This is the real 3am-power-blip path; if any link is missing (auto-login off, OBS not in Login Items, a plist still pointing at `Desktop/` → exit 126) it surfaces here, not at 3am.

Spot-check the controlled Chromium view at least **daily** during the run: the one blind spot the black-frame check can't catch is a GitHub rate-limit / logged-out page (it's bright, not black). The blocked-page sentinel now alerts + skips on those, but a daily eyeball confirms she's roasting real repos, not narrating a wall.

If anything is weird, fix it before the 7-day attempt. Issues compound during unattended runs.

---

## Step 9 — Troubleshooting

### "A job crash-loops with last exit status = 126"

The repo (or the plist's `WorkingDirectory`) is under a **TCC-protected folder** — `~/Desktop`, `~/Documents`, or `~/Downloads`. launchd's shell can't `getcwd`/`exec` there. Fix: move the repo to `~/live-streamer` and rewrite all plist paths (READ FIRST #1), OR grant Full Disk Access to `/bin/bash` + `/usr/bin/python3` (less durable — OS updates reset it). Confirm with `launchctl print gui/$(id -u)/com.heygen.livestream.m1 | grep 'last exit'` → should be 0.

### "Showrunner won't start under launchd but works in Terminal"

99% of the time this is **PATH**. launchd's inherited PATH excludes Homebrew. Check:

```bash
launchctl getenv PATH                 # what launchd thinks PATH is
# Look at ~/Library/Logs/heygen-stream-showrunner.stderr.log for the actual error
# Usually: "uv: command not found"
```

Fix: edit `EnvironmentVariables.PATH` in the plist to include wherever `uv` lives.

### "Chromium opens but the page is blank / black"

Three possible causes:
1. M1 isn't up yet. Wait 20s after `bootstrap m1` before bootstrapping showrunner.
2. The screen has gone to sleep. Check System Settings → Battery → never sleep.
3. macOS Screen Recording permission revoked for OBS. Re-grant in System Settings → Privacy & Security.

### "OBS shows black frames in the stream but locally looks fine"

This is the Screen Recording permission silent-revoke. The obs_heartbeat will eventually catch this via the luminance check — but you may also need to:

1. Open System Settings → Privacy & Security → Screen Recording
2. **Toggle OBS off, then on**
3. Restart OBS

### "Avatar speaks but the cursor doesn't move"

The showrunner's controlled browser may have lost focus to another window. Try:

```bash
launchctl kickstart -k gui/$(id -u)/com.heygen.livestream.showrunner
```

This restarts the showrunner cleanly, which restarts the Chromium process.

### "Everything's running but Twitch shows offline"

OBS is up but not streaming. Check:

```bash
# Open OBS — does the Start Streaming button say "Stop Streaming"?
# If not, OBS needs to be told to start streaming. Either click manually,
# or check that the obs_heartbeat plist has OBS_HEARTBEAT_AUTO_START_STREAM=1.
```

### "Cost cap fired and the show went silent"

The Anthropic daily token cap is hit. The show fell back to safe content (no LLM authoring). To unblock:

```bash
# Reset the cost cap counter manually (start fresh for this day):
rm ~/.heygen-stream/cost_cap.json

# OR raise the cap permanently:
# Edit SHOWRUNNER_COST_DAILY_TOKEN_CAP in the showrunner plist, then kickstart.
```

---

## Step 10 — Post-7-day-soak cleanup

After your first 7-day run:

1. Save a copy of the latest `logs/live-run-archived-*` directory somewhere — you'll want it for postmortem.
2. Check the leaderboard SQLite (`state/verdicts.sqlite`) for total verdicts recorded.
3. Check the showrunner stderr log for unhandled exceptions: `grep -i 'traceback\|error' ~/Library/Logs/heygen-stream-showrunner.stderr.log`
4. Note disk usage of `.browser-profile/` (probably 10-20 GB) and decide if you want to add the weekly cleanup cron.

---

## Quick reference — service order

When the Mac Mini boots:

```
1. macOS Login Window (~5s)
2. Auto-login to operator account (~5s)
3. Desktop appears (~10s)
4. launchd kicks off LaunchAgents in parallel:
     ├─ M1 plist           (Standard priority, ~15s bootstrap → ready)
     ├─ Showrunner plist   (Interactive priority, retries until M1 up, ~30s to first push)
     └─ OBS heartbeat plist (Standard priority, ~2s to first OBS probe)
5. OBS opens (Login Items), starts streaming via heartbeat
6. Show is live on Twitch
```

Total cold-boot to live-on-Twitch: **~90 seconds**.

---

## What's NOT covered here (future work)

- **Native RTMP egress** (skip OBS entirely) — would require ffmpeg pipeline; out of scope
- **Browser restart cadence inside the showrunner** — for now relies on full process restart via launchd; future improvement is in-code periodic browser restart
- **HLS stall mitigation** — known stall pattern in the HeyGen player; mitigation tracked separately
- **Chat ingester plist** — optional; can be modeled on the M1 plist if you decide to run it as a service
- **External monitoring** (Prometheus / Datadog) — `GET /healthz` is the entry point if you wire it up
