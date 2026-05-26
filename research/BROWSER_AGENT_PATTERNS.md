# Browser Agent Patterns

Last updated: 2026-05-23

This note records what we copied/adapted from existing open-source browser-agent work.

## Sources Reviewed

- Browser Use: https://github.com/browser-use/browser-use
  - Local clone used for review: `/Users/ularkimsanov/Desktop/browser-agent-references/browser-use`
  - License: MIT
- OxyMouse: https://github.com/oxylabs/OxyMouse
  - Local clone used for review: `/Users/ularkimsanov/Desktop/browser-agent-references/OxyMouse`
  - License: MIT
- Cloud browser follow-up: [CLOUD_BROWSER_STRATEGY.md](CLOUD_BROWSER_STRATEGY.md)

## Browser Use Patterns To Copy

Browser Use has the right LLM-facing shape:

- Browser state is not just a screenshot. It includes URL, title, tabs, DOM state, screenshot, scroll state, and an indexed selector map.
- Actions are typed and small: navigate, click element, input text, scroll, send keys, switch tab, close tab.
- Element actions refer to known browser-state elements instead of asking the model to invent arbitrary selectors from prose.
- Scroll actions distinguish direction, amount/pages, and optionally a scrollable element.

Decision for live-streamer:

- Copy the contract idea: present indexed visible elements with selector, text, geometry, and affordances.
- Copy the scroll-state idea: tell the planner how many viewport-pages are above/below, whether scrolling is possible, and roughly where the page is vertically.
- Keep our executor as the runtime because it is synchronized to avatar word timestamps. Browser Use optimizes task completion, not media-clock cue timing.
- Implemented: authored cues and manual lab cues can use `element:N`, `index:N`, or `#N`. The director/executor resolve that against the current viewport snapshot before clicking, pointing, typing, or highlighting.
- Remaining caveat: element indexes are snapshot-local. A page-changing cue, scroll, or dynamic rerender can change the index map; the planner should use indexes only for things visible in the current observed scene.

## OxyMouse Patterns To Copy

OxyMouse has the right motion idea:

- Movement generation should be separate from browser execution.
- Paths should have acceleration, cruising, deceleration, corrective movements, and tremor.
- Scroll movement can be generated as a sequence instead of a constant wheel delta.
- Visual testing of generated paths is useful before relying on them in the stream.

Decision for live-streamer:

- Added `showrunner.movement_model` as our dependency-free movement layer.
- The new movement layer is inspired by OxyMouse phases but does not vendor OxyMouse code.
- Current executor uses:
  - `cursor_path()` for Bezier/eased cursor travel with correction,
  - `wheel_deltas()` for eased wheel scrolling,
  - `wander_targets()` for larger reading/browsing drift.

Candidate next step:

- Add a visual movement sampler in the browser lab that can replay `cursor_path`, `wheel_deltas`, and `wander_targets` in isolation and save traces.
- If local movement still looks fake after visual QA, install OxyMouse in the showrunner venv and compare generated traces side by side before deciding whether to adopt it as a dependency.

## Production Constraint

Do not replace the live browser executor with a generic browser agent until the replacement can satisfy all of these:

- OBS-visible headed Chrome output.
- Deterministic cue execution from avatar word timestamps.
- Stable per-action telemetry for the debug UI.
- No hidden retries that desync speech and page motion.
- Explicit cleanup when HeyGen session is stopped/cancelled.
