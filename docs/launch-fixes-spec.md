# Launch fixes — nav latency + score stamp

**For:** the showrunner's Claude Code instance.
**Date:** 2026-06-01. Two independent workstreams; do them in either order.

---

## FIX 1 — nav latency / "back-before-click" (the #1 flow-killer)

### Evidence (from the 15:32 run)
Every full-page GitHub navigation is taking **2–7s**, and the ops are serialized:

| op | exec_ms |
|---|---|
| `navigate` → trending | 4851 |
| `back` (from docs peek, empty target) | 5568 |
| `navigate` → blob | 2264 (fired **3754ms late**) |
| `back` (from blob, empty target) | 3698 |
| `back` → trending (URL target) | **7396** |

The executor already uses the fast `wait_until="domcontentloaded"` ([browser_executor.py:331](../showrunner/showrunner/browser_executor.py#L331), [:888](../showrunner/showrunner/browser_executor.py#L888)), so the slowness is **GitHub pages loading slowly under live load + `page.go_back()` doing a full reload** (GitHub isn't bfcache-eligible).

### Why it looks like "navigating back first before clicking"
Because ops are serialized and a `back` takes 5–7s, the `back` from scene N **finishes during scene N+1**. So the avatar starts the next topic, then the page visibly reverses (the late back), then jumps forward to the new target. Confirmed: the blob `navigate` fired `lag_ms=3754` because the prior `back` (exec_ended) blocked it.

Then it cascades: the delayed cues blow the **2500ms freshness cap** and get **skipped** (`cue_skipped_stale` ×3 this run — e.g. both repo-pointing cues after the 7.4s "back to trending" skipped, so the cursor pointed at nothing while the host named repos).

### The fix (in priority order — do 1 first, it's the real one)
1. **Tab-based cutaways instead of navigate-away-and-back.** For `inspect_link`/`visit_link` cutaways and the browse→repo→trending cycle, keep the prior page alive in a **background tab** and **switch tabs** (instant) instead of `goto`/`go_back` reloading a heavy page. Playwright supports multiple `Page`s in a context (the executor already opens `new_page` at [:1010](../showrunner/showrunner/browser_executor.py#L1010)). This kills both the 5–7s back **and** the bleed-into-next-scene. Specifically:
   - On a cutaway: open the destination in a second tab (or reuse a pool of 2 tabs), bring it to front; on `back`, bring the original tab to front — no reload.
   - For the browse cycle: keep a dedicated **trending tab** always loaded; "back to trending" = switch to it, not reload. Refresh it lazily (only when its trending list is stale), not on every return.
2. **Raise the freshness cap for the first cue after a navigation.** Even with tabs, the first point after a page change can arrive late. Give post-navigation cues a larger `max_cue_lag_ms` (or re-issue a skipped point once the target element is present) so the cursor still lands instead of insta-skipping at 2500ms.
3. **Confirm the load cost.** Log `exec_ms` per nav over a soak; if `domcontentloaded` itself is 5–7s, that's resource contention (OBS + HLS decode + Playwright + orchestrator on one box) — tabs mitigate it by avoiding reloads, but flag it if it persists.

**Acceptance:** in a run, `back`/tab-return ops complete in <1s, no `back` bleeds into the next scene, `cue_skipped_stale` drops to ~0, and the browse "return to trending" is instant. Tests for the tab-switch path.

---

## FIX 2 — score stamp overlay (wiring; the HTML is already built)

The overlay HTML exists: `stream_orchestrator/stream_orchestrator/score_stamp.html`. It's a full-canvas transparent OBS source that **slams a verdict card onto screen** (repo name + big `N/100`, color-graded by band, impact shake, lifts off after ~4.5s). It has a `?demo=<score>&repo=<owner/name>` preview mode. It fires once per new `reveal_id` from its data endpoint. **Your job is the wiring so it fires at the moment the avatar speaks the score.**

1. **Serve the page** — add `@app.get("/overlay/score_stamp")` in `http_server.py`, same pattern as `/overlay/ticker` / `/overlay/show_stats`: read `score_stamp.html`, substitute `{{POLL_MS}}`, return `HTMLResponse`. Poll fast here (~500–800ms) so the reveal lands tight on the spoken number.
2. **Data endpoint** — `@app.get("/overlay/score_stamp_data")` returns the current reveal:
   ```json
   { "reveal_id": "<unique-or-null>", "repo": "owner/name", "score": 72 }
   ```
   `reveal_id` is null/empty when idle. Set it (to a fresh unique value — the verdict segment_id works) when the avatar **speaks** the verdict score. The overlay fires once per new `reveal_id`.
3. **Trigger at SPEAK time, not author time** — this is the crux. The verdict score is the closing sentence, already anchored on the spoken number (the `score_in_last_sentence` / score-closer logic). Hook the moment the **word_tracker reaches the verdict score anchor** (the same mechanism that fires cursor cues) and have the showrunner set the reveal (repo + score + new reveal_id) via an internal call or a `POST /control/score_reveal`. Do **not** set it when the episode is authored (~30s ahead) — it must land as the avatar says "N out of 100."
   - The score + repo are already known (the `Verdict` object + the episode's repo). The only new thing is firing the reveal on the score anchor's spoken event.
4. **Idle reset** — clear `reveal_id` to null a few seconds after the reveal (or when the next episode opens) so a stale verdict can't re-fire on overlay reload.
5. **OBS** — document adding it as a Browser Source at 1920×1080 (one line in the launch/runbook docs alongside the other overlays).

**Acceptance:** in a run, the stamp slams in exactly as the avatar says the score, shows the right repo + number + band color, and lifts off — once per verdict, never on a stale reload. The `?demo=` preview still works.

---

## Sequencing
FIX 1 is the launch-quality blocker (it's strangling the flow). FIX 2 is the high-impact, low-risk shareable moment. Both are independent of the prompt work already committed. Neither blocks the long soak — **the soak should be running while these are built.**
