# live-streamer

24/7 Twitch live-streamer: a HeyGen photo avatar narrates a live browser show. Playwright drives a real visible Chrome window through navigations, scrolls, highlights, and clicks. HeyGen Avatar Realtime v3 generates the avatar's speech with word-level timestamps so the cursor moves when the avatar says "let me click here" — not five seconds later.

This is a standalone extraction from the broader experiment-framework repo. Everything needed to run is in this directory.

## Quick start

Use the scripts when you do not want to remember flags.

```bash
# One-time or whenever Google login expires.
# This opens a headed Chrome profile you can sign into manually.
scripts/01-login-browser-profile.sh
# After login finishes, stop it with Ctrl-C before the autonomous run.

# Terminal 1 - Module 1, HeyGen session manager + OBS browser sources.
scripts/02-start-avatar.sh

# Terminal 2 - autonomous local headed Chrome showrunner.
scripts/03-run-autonomous-show.sh

# Optional - open local viewer/debug pages.
scripts/04-open-local-views.sh

# Cleanup if a local process is stuck.
scripts/00-stop-local-processes.sh
```

The login script and autonomous script share the same dedicated Chrome profile at `.browser-profile` by default. Do not run the login lab and autonomous show at the same time; Chrome profiles are single-writer state. Use a dedicated Google account, not your personal/default Chrome profile.

Manual equivalent, three terminals. M1 first; showrunner brings up its own browser.

```bash
# Terminal 1 — Module 1 (HeyGen session manager + OBS browser sources)
cd stream_orchestrator
uv sync
export HEYGEN_API_KEY=...   # see stream_orchestrator/.env.example
STREAM_ORCHESTRATOR_EXTERNAL_PRODUCER_MODE=1 uv run python -m stream_orchestrator
# Wait for `supervisor.session_ready` in logs.

# Terminal 2 — showrunner (LLM planner + Playwright browser)
cd showrunner
uv sync
uv run playwright install chromium   # one-time
export ANTHROPIC_API_KEY=...
uv run python -m tools.run_autonomous_loop --real-llm --headed --fullscreen --max-scenes 3 --timeout-sec 600

# (Optional) open the eye-check debug UI in a regular browser tab
open http://127.0.0.1:8765/debug
```

**OBS scene**:
- Browser source at `http://127.0.0.1:8765/` (the avatar, 1920×1080)
- Browser source at `http://127.0.0.1:8765/captions` (1920×220, position over avatar)
- Window Capture of the Playwright Chrome window the showrunner spawns (the main scene)

## What lives where

| Directory | Role | Runs as a process |
|---|---|---|
| [`stream_orchestrator/`](stream_orchestrator/) | M1 — HeyGen session lifecycle, hot-swap HLS rotation, the integration surface for everything else. Owns the OBS browser sources (`/`, `/captions`, `/activity`, `/debug`) and the `/producer/*` + `/activity/segments` HTTP contract. | ✅ yes |
| [`showrunner/`](showrunner/) | The content brain. LLM planner authors scenes (narration + browser action plan + cues); browser_executor performs them via Playwright; word_tracker fires cues on HeyGen's per-word timestamps so visuals land in sync with speech. | ✅ yes |
| [`script_producer/`](script_producer/) | Legacy minimal slice. Only 5 files (`word_tracker.py`, `markers.py`, `cues.py`, `config.py`, `persistence.py`) — the showrunner imports these as a library via a sys.path hack in `showrunner/tools/*.py`. **No M2 daemon process runs.** | ❌ never started; library import only |

## Docs

- **[TECHNICAL_OVERVIEW.md](TECHNICAL_OVERVIEW.md)** — start here. Architecture diagram, sync model (three clocks + the anchor that bridges them), end-to-end cue trace, current open problems P0-P5, file map, asks for help. Written for teammates jumping in.
- **[STATUS.md](STATUS.md)** — running engineering changelog. What changed when and why.
- **[HANDOFF.md](HANDOFF.md)** — historical context from the Module 2 verification phase.
- **[showrunner/DEMO_RUNBOOK.md](showrunner/DEMO_RUNBOOK.md)** — showrunner-specific demo commands and SQLite event-log queries.
- **[stream_orchestrator/RUN.md](stream_orchestrator/RUN.md)** — M1 operational notes.
- **[stream_orchestrator/ARCHITECTURE.md](stream_orchestrator/ARCHITECTURE.md)** — M1 design doc.
- **[api_references/README.md](api_references/README.md)** — index of the 29 Avatar Realtime v3 source files mirrored from the HeyGen monorepo (controller, services, DTOs, workflow, activities, worker configs, streaming infra, tests). Read-only documentation snapshot.
- **[research/CLOUD_BROWSER_STRATEGY.md](research/CLOUD_BROWSER_STRATEGY.md)** — Bright Data / Browser Use Cloud review and how they should fit without breaking local media-clock sync.

## Test suites

Each package has its own venv (managed by `uv`). To run all three:

```bash
cd stream_orchestrator && uv run pytest -q   # ~115 tests, ~70s
cd ../showrunner      && uv run pytest -q   # ~152 tests, <2s
cd ../script_producer && uv run pytest -q   # ~16 tests (subset of legacy suite), <1s
```

All three should be green.

## Why the legacy `script_producer/` directory still exists

The showrunner needs `word_tracker.py` (~750 lines of marker-parsing + word-timestamp scheduling). That file lived in `script_producer/script_producer/` in the original repo. Rather than refactor it into the showrunner package, we kept it where it was and the showrunner imports it via:

```python
# from showrunner/tools/run_autonomous_loop.py
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "showrunner", _REPO_ROOT / "script_producer"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from script_producer.word_tracker import WordTracker
```

This standalone repo keeps that structure so the import works without changes. The only files in `script_producer/script_producer/` are the 5 that the showrunner actually imports. Everything else (the M2 daemon's tier_generator, Claude client, GitHub fetcher, etc.) was dropped.

**Cleanup that's NOT yet done**: properly fold `word_tracker.py` + `markers.py` into the `showrunner/` package, drop the sys.path hack, delete `script_producer/`. Mechanical work, ~1-2 hours. See `script_producer/script_producer/LEGACY_REPO_REVIEW_PROTOTYPE.md` in the original repo for the intent.

## What was excluded from the extraction

- **`activity_screen/`** (Module 3) — Playwright PNG screenshotter for the old `/activity` browser source. Unused in the showrunner architecture. If you need it back, it lives in the original `experiment-framework/activity_screen/`.
- **The HeyGen monorepo** (movio/, heygen/, etc.) — but the 29 Avatar Realtime v3 source files actually needed for server-behavior debugging are mirrored under [`api_references/`](api_references/) (read-only, paths preserved). See [`api_references/README.md`](api_references/README.md) for the index.
- **`ai-twitch-streamer/`** — a prior abandoned attempt at this same idea. Explicitly excluded.

## Current state and known problems

See [TECHNICAL_OVERVIEW.md § Current open problems](TECHNICAL_OVERVIEW.md#current-open-problems-in-priority-order). Short version:

| Problem | Status |
|---|---|
| P0 — pipeline overcommit when M1 keepalive runs hot (runway goes negative) | Mitigated: paused keepalive removed; needs live verification |
| P1 — showrunner pusher deadlock when CUEs fail/skip | Fix landed in this session; verify on next run |
| P2 — word_tracker doesn't recompute fire times on anchor update | Open — known workaround pattern in `captions.html` |
| P3 — keepalive content interjects mid-stream | Removed |
| P4 — substring-based block detection is brittle | Patched for AUTH_WALL on green tier; bigger fix wants DOM inspection |
| P5 — HeyGen 1-hour session cap re-fires `seed_text` | Open, not P0 |

Tests pass (M1 115 / showrunner 152 / script_producer ~16). All bugs are runtime/integration issues, not unit-test regressions.

---

*Extracted from experiment-framework on 2026-05-22. See STATUS.md for the running engineering changelog and TECHNICAL_OVERVIEW.md for the architecture.*
