# live-streamer

**A 24/7 AI live-streamer.** A HeyGen photo avatar hosts a continuous Twitch show:
it drives a real, visible Chrome window — navigating, scrolling, highlighting, and
clicking through live web pages — and narrates what it sees in real time. Viewers
drop GitHub repositories in chat; the avatar pulls them up and roasts them on air.

The load-bearing trick is **word-level timestamp sync**. HeyGen's Avatar Realtime
API returns per-word timestamps for the avatar's speech, so an on-screen cursor
moves at the exact moment the avatar says "let me click here" — not five seconds
before or after. Speech, video, and browser action stay locked to one clock.

**A representative week in production:** ~155 hours live · 417 streaming sessions ·
5,765 text pushes to the avatar · ~70 ms median API-ack latency.

## How it works

Four independent Python packages cooperate. The showrunner is the brain; the
stream orchestrator (M1) owns the HeyGen session and the OBS-facing surfaces.

```mermaid
flowchart TD
    viewer([Twitch viewers]) -->|drop GitHub URLs| chat[Twitch chat]
    chat --> ingester[chat_ingester<br/>IRC reader + URL filter<br/>Haiku 4.5 pre-bakes acks]
    ingester -->|SQLite queue| showrunner

    subgraph showrunner["showrunner  (the content brain)"]
        direction LR
        author[Episode author<br/>Claude Opus 4.8]
        reactive[Reactive planner<br/>Claude Sonnet 4.6]
        executor[Browser executor<br/>Playwright]
        tracker[word_tracker<br/>cue scheduler]
        author ~~~ reactive ~~~ executor ~~~ tracker
    end

    showrunner -->|push scene:<br/>narration + browser plan + cues| m1[stream_orchestrator M1<br/>session lifecycle + HTTP/SSE]
    m1 <-->|text in / audio + HLS + per-word SSE| heygen[(HeyGen<br/>Avatar Realtime API)]
    showrunner -->|navigate / scroll / highlight / click| chrome[Visible Chrome window]

    m1 -->|avatar video + captions| obs[OBS Studio]
    chrome -->|window capture| obs
    obs -->|RTMP| twitch([Twitch])
```

**The roast lifecycle**, from a URL in chat to a verdict on screen:

```mermaid
flowchart TB
    subgraph top [ ]
        direction LR
        A["1 · Viewer drops a<br/>GitHub URL in chat"] --> B["2 · chat_ingester filters + queues it<br/>Haiku pre-bakes an acknowledgement"] --> C["3 · Episode author Opus 4.8 fetches<br/>the repo and writes a scene:<br/>narration + browser plan + cues"] --> D["4 · Browser executor drives<br/>Chrome to the repo via Playwright"]
    end
    subgraph bottom [ ]
        direction LR
        E["5 · M1 sends narration to HeyGen;<br/>per-word timestamps stream back"] --> F["6 · word_tracker fires each cue on the<br/>spoken word — cursor, highlight, scroll in sync"] --> G["7 · Verdict is stored and shown<br/>on the leaderboard overlay"]
    end
    D --> E
    style top fill:none,stroke:none
    style bottom fill:none,stroke:none
```

## Prerequisites

- **Python 3.11** (every package pins `requires-python = ">=3.11"`)
- **[uv](https://github.com/astral-sh/uv)** for dependency / virtualenv management
- **OBS Studio** with the obs-websocket plugin (streaming + egress heartbeat)
- **Chrome / Chromium** (the showrunner installs its own via Playwright)
- A **HeyGen** API key (Avatar Realtime) and an **Anthropic** API key
- **macOS** if you want the unattended `launchd` operation described in
  [docs/operations/mac-mini-setup.md](docs/operations/mac-mini-setup.md); the core
  packages themselves are OS-agnostic

## Setup

```bash
# Fill in your keys — one root .env serves all three runtime components.
cp .env.example .env && $EDITOR .env      # ANTHROPIC_API_KEY + HEYGEN_API_KEY (+ Twitch creds)

# Create each package's uv virtualenv.
cd stream_orchestrator && uv sync && cd ..
cd showrunner          && uv sync && uv run playwright install chromium && cd ..
cd chat_ingester       && uv sync && cd ..
cd script_producer     && uv sync && cd ..

# One-time Google login in the show's dedicated Chrome profile (stop with Ctrl-C).
scripts/01-login-browser-profile.sh
```

The login script and the autonomous show share the same dedicated Chrome profile
(`.browser-profile` by default). Don't run them at the same time — Chrome profiles
are single-writer. Use a dedicated Google account, not your personal one.

## Running the show

The `scripts/` wrappers exist so you don't have to remember flags. Bring up M1
first; the showrunner spawns its own browser.

```bash
# Terminal 1 — M1 (HeyGen session manager + OBS browser sources, port 8765)
scripts/02-start-avatar.sh
# wait for `supervisor.session_ready` in the logs

# Terminal 2 — the autonomous, headed-Chrome showrunner
source .env && scripts/03-run-autonomous-show.sh

# Terminal 3 (optional) — Twitch chat ingester (Module 4)
# Viewers drop GitHub URLs; the avatar acknowledges them by name, navigates,
# and roasts. Requires SHOWRUNNER_EPISODE_MODE=true (already set if you sourced .env).
source .env && scripts/05-run-chat-ingester.sh

# Optional helpers
scripts/04-open-local-views.sh        # open local viewer / debug pages
scripts/00-stop-local-processes.sh    # clean up a stuck local process
```

**OBS scene** — three sources pointed at the running M1:

- Browser source `http://127.0.0.1:8765/` — the avatar (1920×1080)
- Browser source `http://127.0.0.1:8765/captions` — captions strip (1920×220, over the avatar)
- Window Capture of the Playwright Chrome window the showrunner spawns (the main view)

For unattended 24/7 operation on a Mac Mini (launchd plists, system settings, OBS
heartbeat, a 7-day soak checklist), see
[docs/operations/mac-mini-setup.md](docs/operations/mac-mini-setup.md).

## Tests

Each package ships its own `pytest` suite. Run from inside the package directory:

```bash
cd stream_orchestrator && uv run pytest -q
cd showrunner          && uv run pytest -q
cd chat_ingester       && uv run pytest -q
cd script_producer     && uv run pytest -q
```

The `showrunner/` suite additionally carries opt-in live tests (real Anthropic +
real Chromium) behind the `live` marker, deselected by default:

```bash
cd showrunner && uv run pytest -m live -q     # requires ANTHROPIC_API_KEY
```

## Architecture

| Directory | Role | Long-running process? |
|---|---|---|
| [`stream_orchestrator/`](stream_orchestrator/) | **M1** — HeyGen Avatar Realtime session lifecycle, hot-swap HLS rotation, and the OBS browser sources (`/`, `/captions`, `/debug`) plus the `/producer/*` and `/activity/segments` HTTP/SSE contract. | yes |
| [`showrunner/`](showrunner/) | The content brain. The LLM scene planner authors scenes (narration + browser action plan + cues); the browser executor performs them via Playwright; `word_tracker` fires cues on HeyGen's per-word timestamps so visuals land in sync with speech. | yes |
| [`chat_ingester/`](chat_ingester/) | Twitch chat reader → URL filter → SQLite queue the showrunner consumes. Pre-bakes per-message acknowledgements with Claude Haiku 4.5. | yes |
| [`script_producer/`](script_producer/) | Minimal library slice imported by the showrunner (`word_tracker.py`, `markers.py`, `cues.py`, `config.py`, `persistence.py`). No standalone daemon runs. | no (import only) |

Start with **[TECHNICAL_OVERVIEW.md](TECHNICAL_OVERVIEW.md)** — the architecture
diagram, the three-clocks sync model and the anchor that bridges them, an
end-to-end cue trace, and the current open problems. Other docs:

- [stream_orchestrator/ARCHITECTURE.md](stream_orchestrator/ARCHITECTURE.md) — M1 design doc
- [stream_orchestrator/RUN.md](stream_orchestrator/RUN.md) — M1 operational notes
- [showrunner/DEMO_RUNBOOK.md](showrunner/DEMO_RUNBOOK.md) — showrunner demo commands and event-log queries
- [chat_ingester/README.md](chat_ingester/README.md) — chat pipeline details
- [HOST_CHARACTER.md](HOST_CHARACTER.md) — the host's persona and voice rules
- [docs/superpowers/specs/](docs/superpowers/specs/) — feature design specs
- [research/](research/) — browser-agent and cloud-browser research notes

## License

Released under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md)
to get set up for development.
