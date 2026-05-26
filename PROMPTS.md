# Prompt Map

Last updated: 2026-05-25

This file is the operator map for where the live-streamer prompts actually live.
The source of truth is code, not this summary.

## Source Files

- `showrunner/showrunner/llm_scene_planner.py`
  - `STABLE_SYSTEM_PROMPT`: main browser-director / host-character / cue-authoring prompt.
  - `SCOUT_SYSTEM_PROMPT`: picks the next safe public page before authoring.
  - `_build_user_message()`: builds the per-turn payload with current page text, viewport elements, scroll state, screenshot metadata, memory, and recently visited URLs.
  - `_scene_repair_user_message()`: repair prompts when Claude returns an invalid scene.
- `showrunner/tools/run_autonomous_loop.py`
  - `--show-goal` / `SHOWRUNNER_SHOW_GOAL`: high-level show direction for a run.
  - `--autonomy-mode` / `SHOWRUNNER_AUTONOMY_MODE`: `focused`, `curious`, or `free`.
- `showrunner/showrunner/autonomous_loop.py`
  - `_seed_prompt_memory()`: initial compact memory summary for the show.
- `HOST_CHARACTER.md`
  - Human-readable character brief. Useful for editing, but not automatically injected unless mirrored into the prompt/memory.
- `showrunner/showrunner/safe_fallback.py`
  - Stream-safe fallback narration when the real planner fails.
- `showrunner/tools/eval_llm_scene_planner.py`
  - Eval scenario goals and the eval-only memory used for prompt testing.

## Current Intent

The live prompt tells Claude it is the browser director for a live AI streamer.
The avatar speaks its narration, and the browser cues fire against spoken word
timestamps. The desired behavior is a live public-web software critic, not a
static narrator.

Key prompt goals:

- Act like the browser is a camera and the cursor is the host's hand.
- Use visible evidence before roasting.
- Prefer README/product/demo/docs substance over metadata.
- Use active cue stacks when they make the page feel explored:
  `point -> scroll -> highlight`, `wander -> scroll -> point -> click`,
  `highlight -> google_search`, or `scroll -> highlight -> back`.
- Keep page-changing cues as final handoffs. The next planner turn must observe
  the new page before narrating it.
- Keep each scene inside the 17-20 second speech budget.

## How To Inspect The Actual Prompt

```bash
cd /Users/ularkimsanov/Desktop/live-streamer
sed -n '60,185p' showrunner/showrunner/llm_scene_planner.py
```

To inspect the exact sanitized messages sent during a real eval:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer/showrunner
uv run python -m tools.eval_llm_scene_planner --real-llm --scenario github_repo --turns 1 --no-scout --execute-cues --out-dir /tmp/showrunner_prompt_peek
```

Then open the generated `llm_call_*.json` files under the run directory.
