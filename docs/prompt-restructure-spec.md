# Episode-author prompt: diet + restructure (with pacing & deep-code folded in)

**For:** the showrunner's own Claude Code instance.
**Author of spec:** verifier instance (read the full prompt + show_voice + starvation_watchdog before writing this).
**Date:** 2026-06-01.

---

## Why this exists (the diagnosis)

The `episode_author` system prompt is **~12,800 tokens / 310 lines** assembled from
`_AUTHOR_HEADER` (8,037 tok) + `SHOW_VOICE` (3,713 tok, shared) + `_CALIBRATION_LADDER` (588) + `_OUTPUT_FORMAT` (468).

Per HeyGen's own "Building Good Agents with Astral" guide (Abhay Zala, Hyperframes team):
- **Hyperframes cut their prompt ~18k → ~8–9k tokens and quality *improved*.**
- **"Context rot begins at turn one"** — every unnecessary token dilutes attention *immediately*.
- **"Lost in the Middle"** — the model attends to the **start** of the prompt and the **most recent** input; the **middle is recalled least reliably.**

Our most-*violated* rules live in the dead middle, and that's not a coincidence:

| Rule | Location | Violation last runs |
|---|---|---|
| ≤50 words/scene | header line 72 (mid) | scenes ran 58–71 words |
| Scroll only goes down | header lines 63/69/144 (mid) | 24 backward cues/run |
| Cite short + verbatim 3–8 words | header line 78 (mid) | 23 under_grounded/run |

The rule it *follows* (HARDCORE persona) sits near the top (line 45). **We've been "fixing" each violation by adding another mid-prompt rule — growing the middle, making it worse.** The fix is the opposite: **cut the redundancy, restructure for attention, pull the violated rules to the top and restate them at the very end.**

**Already-correct, do NOT touch:** dynamic state (`memory`, recent-phrases, `source_files`) is in the **user message**, not the system prompt (`episode_author.py:483` comment confirms). Prefix caching is preserved. Keep it that way — never move per-episode data into the system prompt.

---

## Hard constraints (read before editing)

1. **`SHOW_VOICE` is shared.** `grep -rn "SHOW_VOICE\|VOICE_TAGS" showrunner/` before editing — it's imported by the reactive scene planner (`llm_scene_planner.py` `STABLE_SYSTEM_PROMPT`) too. Voice-only content stays in `SHOW_VOICE`; mechanics stay with each caller. The diet pulls *duplicated voice* OUT of `_AUTHOR_HEADER` (which restates persona/tone `SHOW_VOICE` already owns) — it does **not** gut `SHOW_VOICE`.
2. **`VOICE_TAGS` is test-pinned.** `test_voice_tags_advertised_in_show_voice_are_all_stripped` requires every advertised tag to also be in `_VOICE_CONTROL_TAG_RE` in `segment_plan.py`. If you add a pacing tag, sync both + the test.
3. **No persona/voice *rule changes* in Phase 1.** Phase 1 is pure restructure: same rules, fewer words, reordered. The operator has locked the persona ([memory: project_roast_persona_direction]) and must approve any *content* change. Phases 2–3 add only the already-agreed pacing + deep-code behaviors.
4. **Parser invariants stay.** Beat-label rules (`claim` first, `verdict` last, no dup labels, metadata-beat dropped in `_parse_scene_dict`), cue-kind set, JSON shape — unchanged. You're rewording the prompt, not the parser.

---

## The redundancy map (what to collapse)

Each concept below is currently stated 4–6× across the two files. Collapse each to **one** authoritative statement.

| Concept | Currently restated at | Action |
|---|---|---|
| Monotonic scroll / document order / progressive discovery | header 38, 41, 63, 65–68, 69, 144 (**6×**) | Collapse to ONE "SCROLL ONLY GOES DOWN" block near the top (~10 lines). Biggest single cut. |
| Never fabricate / receipts always | header 51, 60, 61; SHOW_VOICE 105 (**4×**) | One hard rule (top). Drop the dupes. |
| Roast work not person / safety | header 52; SHOW_VOICE 97, 107–109, 113 (**4×**) | One hard rule in header + keep SHOW_VOICE's SAFETY HARD LINES (shared). Cut the rest. |
| Originality / banned static phrases | header 74, 75, 76; SHOW_VOICE 125–129 (**2 lists**) | Merge to ONE banned-phrase list. Keep the pointer to the dynamic `memory` list (3b). |
| HARDCORE / 95-5 / dismissive | header 45, 46; SHOW_VOICE 73–75, 78 | Voice lives in SHOW_VOICE — **cut from header**. |
| Metadata-is-not-a-beat | header 43, 100, 136; output 198 | One rule + one compressed cue-text grounding note. |
| Cue density + anchor timing | header 81–85, 87–98 | Merge into one "CURSOR & CUES" block ("point at every named receipt; anchor at first mention"). |
| Banned narrator-isms / meta-leak | header 53; SHOW_VOICE 136–143 | Keep in SHOW_VOICE (voice); drop header dupe. |
| visit_link vs inspect_link | header 152–171 (~20 lines) | Compress to ~8: flash vs dwell; required when peeks exist; not on verdict; look-don't-operate. |

Expected: `_AUTHOR_HEADER` 138 → ~70–80 lines; total **~12.8k → ~8–8.5k tokens even after Phases 2–3.**

---

## Target architecture (attention-ordered)

Astral's recommended shape — Identity → guidance → behavioral rules → output — adapted so the **most-violated rules sit at the top, and the non-negotiables are restated at the very end (recency):**

```
1. IDENTITY & THE SHOW            (tight: who the host is + "guided README skim, document order, live discovery")
2. THE HARD RULES  ◄ TOP          (the 5 most-violated, stated once, sharply — see below)
3. WHAT TO ROAST                  (claim-vs-delivered, receipts, modern-dev archetype [triggered], jargon, metadata-not-a-beat)
4. COMEDIC RHYTHM   ◄ NEW (Spec A) (vary length, pauses, reaction beats, verbal callbacks)
5. CURSOR & CUES                  (density + anchor timing merged; cursor-as-performer [Spec A]; visit/inspect_link; code review [Spec B])
6. VOICE & TONE                   (= SHOW_VOICE, compressed of dupes; owns persona/cursing/safety/tags/banned-isms)
7. VERDICT & SCORING              (= ladder; score-is-closing-beat)
8. OUTPUT FORMAT                  (JSON schema)
9. THE NON-NEGOTIABLES, AGAIN  ◄ END  (re-list the 5 hard rules in ~6 lines — recency anchor)
```

**The 5 HARD RULES** (section 2, pulled up from the middle, and echoed verbatim in section 9):
1. **≤50 words/scene — count them.** (Phase 2 adds: *and vary length scene-to-scene; the cap is a ceiling, not a target.*)
2. **The scroll only goes down.** Episode-wide monotonic; callbacks are verbal, never a re-scroll.
3. **Cite short + verbatim (3–8 words) or don't name it.** If you can't quote it exactly from the page, leave it out of *both* narration and cues.
4. **Never fabricate.** Every burn anchors to a real on-page receipt.
5. **Roast the work, never the person.**

---

## Phase 1 — diet + restructure (do this first, alone)

Pure restructure. **No rule changes.** Execute the redundancy map into the target architecture.

**Acceptance:**
- Assembled `EPISODE_AUTHOR_SYSTEM_PROMPT` ≤ **~8,500 tokens** (measure: `len(P)//4`). Report before/after.
- All existing tests green (`test_episode_author.py`, voice-tag pin, parser tests).
- **Soak (≥45 min, `SHOWRUNNER_MAX_SCENES=0 SHOWRUNNER_TIMEOUT_SEC=0`, primary clock player up):** word-cap violations, `backward_jump_dropped`, and `under_grounded` should drop **without any new rules** — that's the proof the rules were unread, not wrong. Report the three counts vs the last comparable run.

Do not start Phase 2 until Phase 1's soak confirms the diet held (no persona regression, metrics flat-or-better).

---

## Phase 2 — pacing, reaction beats, cursor-as-performer (Spec A)

Fold into sections 2.1, 4, 5. **Cut equivalent bloat to stay net-flat on tokens.**

- **Vary scene rhythm.** The ≤50-word cap is a CEILING. Mix: some scenes a 10–15-word punch, some a slow build, some a one-line reaction. **Consecutive scenes must not all be the same length/shape.** (Add to hard rule #1.)
- **Deliberate pauses.** Use `[pause]`/`[long pause]` as comedy tools — a beat *after* a big burn to let it land, a beat *before* a punchline to build. **Verified safe:** these render as TTS silence inside a continuously-playing video; `currentTime` keeps advancing and the buffer stays full, so the starvation watchdog (12s freeze + empty-buffer) cannot fire on a 1.5s pause. No watchdog change needed.
- **Reaction beats.** Occasionally react like a human watching live — a stunned "…are you serious," a dry `[laughs]`, a beat of disbelief — not even-keel narration. Energy rises and falls.
- **Verbal callbacks (NOT cursor backtracks).** Reference an earlier burn later in the episode — *verbally only*. The cursor still never scrolls up (hard rule #2 stands). A callback is a line, not a re-scroll.
- **Cursor as performer — dwell on the punchline.** The cheap, robust win: **anchor the receipt cue right *before* a `[pause]`, and emit no cue during the pause** → the cursor naturally holds on the damning line while it breathes. This is a *prompt-level anchor-placement* rule; no executor change. Add to the CURSOR & CUES block: "to dwell, land the cue then pause; don't fire a new cue mid-pause."
  - *Optional / later:* true cursor gestures (circle, hover-in-disbelief, fast-scroll-as-gag) need new executor ops in `browser_executor.py`. Scope as a separate follow-up, not Phase 2.

**Acceptance:** suites green; soak shows **varied scene lengths** (not all ~48 words), pauses present, and cursor dwelling on the punchline through a pause (spot-check the trace). No rise in `backward_jump_dropped` from the new callbacks.

---

## Phase 3 — deeper code & folder exploration (Spec B)

Fold into section 5's code-review block + extend candidate selection. Keep the gating ("only when the code earns it"), the line-anchor pointing, and the structural excerpt — those already work.

- **Open `tests/`.** If it's `assert True`, three trivial files, or empty against a "battle-tested / 92% coverage" claim — open the test dir and mock the coverage claim against the actual contents.
- **Claim-vs-code side by side.** README promises X, a source file shows Y → open the file, point at the contradiction (source + line-anchors already available).
- **Walk the structure.** Visually traverse the file tree as a receipt: "a 'framework' that's one 600-line file," "an 'enterprise platform' with no tests dir." Recursive tree is already fetched.
- **Candidate selection** (`episode_capture.py` `select_source_paths_via_llm` / `_pick_candidates_from_tree`): consider **tests + the entry file + the most-central module** — pick the 2–3 that best expose the gap, not just one core file. Respect the existing per-file/total source budget (`_SOURCE_PER_FILE_CHARS` 8000 / `_SOURCE_TOTAL_CHARS` 20000) — if 3 files blow it, prefer excerpts over dropping a file.

**Acceptance:** suites green; a soak run where it opens `tests/` or walks the structure (not just one file), with the cursor landing on the cited lines. Still gated — boring code is still skipped.

---

## Token budget (the discipline that makes this stick)

| Stage | Target |
|---|---|
| Current | ~12,800 tok |
| After Phase 1 (diet) | ≤ ~8,500 tok |
| After Phases 2+3 (add A+B, cut equivalent) | **≤ ~8,500 tok (stay flat)** |

Every addition in Phase 2/3 must be paid for by a cut elsewhere. We do not climb back toward 18k. Report the assembled token count at the end of each phase.

---

## What to report back

After each phase: (1) before/after token count, (2) test status, (3) the soak metrics named in that phase's acceptance block, vs the prior comparable run. The whole bet is that **Phase 1 alone improves rule-following** — if the word-cap/backward/under_grounded counts don't drop after the diet, say so plainly; that would mean the problem isn't placement and we rethink.
