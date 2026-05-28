# Voice-tags expansion patch

**Date:** 2026-05-28 · **Status:** ✅ APPLIED 2026-05-28 (verified by audit). All three parts shipped.
**Files touched:** 4 (segment_plan.py · show_voice.py · llm_scene_planner.py · test_segment_plan.py)
**Background:** see `2026-05-28-prompts-and-audio-tags.md` in this same directory for the full audit + research.

> **Audit result:** the `_VOICE_CONTROL_TAG_RE` regex in [segment_plan.py:14-34](../../showrunner/showrunner/segment_plan.py#L14-L34) already contains all the tags from Parts A and B (`deadpan`, `exasperated`, `snarky`, `disappointed`, `surprised`, `serious`, `playful`, `gasps?`, `yawns?`, `(?:short|long)?pause`). The contract test `test_voice_tags_advertised_in_show_voice_are_all_stripped` exists in [test_segment_plan.py](../../showrunner/tests/test_segment_plan.py) and passes. SHOW_VOICE has the expanded VOICE-CONTROL TAGS block. The reactive prompt uses `{VOICE_TAGS}` template substitution so both prompts share the same canonical library. **Nothing left to apply.** The remainder of this doc is historical reference for what the patch did.

---

This was a ready-to-apply patch in three small parts. Total work ≈ 10 minutes. Each part is independent — apply Part A alone (just the bug fix) if you don't want the expanded voice library yet.

---

## Part A — Bug fix only (~3 min)

This is the **minimum change** to stop `[deadpan]` from leaking into spoken audio.

### A1. `showrunner/showrunner/segment_plan.py`

**Find** (lines 14-22):

```python
_VOICE_CONTROL_TAG_RE = re.compile(
    r"\[(?:"
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|sarcastic|curious|excited|mischievously|"
    r"snorts?|hesitates|pause"
    r")\]",
    re.IGNORECASE,
)
```

**Replace with:**

```python
_VOICE_CONTROL_TAG_RE = re.compile(
    r"\[(?:"
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|sarcastic|curious|excited|mischievously|"
    r"snorts?|hesitates|pause|"
    # 2026-05-28: deadpan was advertised in SHOW_VOICE but never stripped
    # — leaked into spoken_text and misaligned word_tracker by ~9 chars
    # per scene. Adding here closes the prompt-vs-strip-regex gap.
    r"deadpan"
    r")\]",
    re.IGNORECASE,
)
```

### A2. `showrunner/tests/test_segment_plan.py`

**Add after the existing `test_strip_voice_control_tags_leaves_unknown_brackets_alone` (line 99)**:

```python
def test_strip_voice_control_tags_handles_deadpan() -> None:
    """Pin the bug fix from 2026-05-28: [deadpan] was advertised in the
    SHOW_VOICE prompt but never stripped by the regex, so when the LLM
    emitted "[deadpan] this repo is hot garbage" the alignment_text still
    contained the literal `[deadpan]` and word_tracker mis-aligned cue
    offsets by ~9 characters."""
    assert strip_voice_control_tags("[deadpan] this is bad.") == "this is bad."
    assert strip_voice_control_tags("Okay, [DeadPan] now we look.") == "Okay, now we look."
```

### A3. Verify

```bash
cd showrunner && uv run pytest tests/test_segment_plan.py -q
```

Expected: passing tests grow by one. **No other test should break.**

---

## Part B — Expanded voice library + contract test (~5 min)

Adds ~10 more tags + a permanent guard against future prompt-vs-regex drift.

### B1. `showrunner/showrunner/segment_plan.py`

**Apply Part A first**, then replace the regex once more:

```python
_VOICE_CONTROL_TAG_RE = re.compile(
    r"\[(?:"
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|sarcastic|curious|excited|mischievously|"
    r"snorts?|hesitates|pause|"
    # Expanded 2026-05-28 — additional Eleven v3 audio tags used by
    # SHOW_VOICE to give the host a wider delivery range. Pattern matches
    # both [pause]/[short pause]/[long pause] via the optional prefix.
    r"deadpan|exasperated|snarky|gasps?|disappointed|surprised|"
    r"serious|playful|yawns?|(?:short\s+|long\s+)?pause"
    r")\]",
    re.IGNORECASE,
)
```

### B2. `showrunner/showrunner/show_voice.py`

**Find** (the single voice-tags line — currently around line 37):

```
- At most one short voice-control tag per scene ([laughs] / [sighs] / [sarcastic] / [deadpan]). Never in the first three words.
```

**Replace with this block** (slots into the same place — inside the DELIVERY section):

```
VOICE-CONTROL TAGS — up to TWO per scene to vary delivery. Never in the first three words. Never inside a cue anchor.

  DELIVERY (changes how a line sounds, doesn't add a sound):
    [deadpan]       — flat, expressionless (the staple — use for absurd facts before reacting)
    [sarcastic]     — sarcastic rises/falls
    [exasperated]   — frustrated, almost giving up (perfect for "another LangChain wrapper" energy)
    [snarky]        — mean-spirited but playful (the show's default mode)
    [disappointed]  — the rare "this could have been good"
    [mischievously] — playful setup-then-knockdown
    [serious]       — tone shift for the verdict
    [whispers]      — conspiratorial aside
    [curious]       — inquisitive lift before the receipt
    [surprised]     — sharp inhale + rising pitch ("Wait — *that's* the install command?")

  REACTIONS (adds a sound — use sparingly, max 1 per scene):
    [laughs]        — short laugh (the rare 5% positive)
    [chuckles]      — quiet dry laugh
    [snorts]        — derisive snort
    [sighs]         — audible sigh (resignation)
    [exhales]       — slow deliberate breath out
    [gasps]         — mock surprise
    [clears throat] — awkward-moment effect
    [yawns]         — boredom at yet-another-X

  PACING (replaces ... for controlled silence):
    [pause]         — ~0.5s
    [short pause]   — ~0.25s
    [long pause]    — ~1-1.5s for dramatic effect before a verdict

Also use punctuation: `...` for trailing-off, `—` for cuts, ALL CAPS for stress ("READ the LICENSE"), repeated letters for drawn-out delivery ("nooo").

Two tags max per scene. Never stack them ([laughs][sighs] is unreliable). Never use one inside the first three spoken words. Never put a tag inside a cue anchor.
```

### B3. `showrunner/showrunner/llm_scene_planner.py`

The reactive prompt has its own (different) voice-tag list at lines 173-174. **Replace** both lines with a pointer to SHOW_VOICE so the lists can't drift:

**Find** (lines 173-174):

```
- You may use at most ONE short voice-control tag per scene, and only if it genuinely improves delivery: [laughs], [sighs], [whispers], [sarcastic], [curious], [excited].
- Never put a voice-control tag inside a cue anchor, and avoid placing one in the first three spoken words. Tags are for delivery only; the browser sync layer ignores them.
```

**Replace with:**

```
- Voice-control tags follow the SHOW_VOICE library (delivery / reaction / pacing brackets). Up to TWO per scene, never in the first three words, never inside a cue anchor. Tags are for delivery only; the browser sync layer ignores them.
```

This keeps the reactive prompt consistent with the episode prompt — both pull from SHOW_VOICE which now has the canonical tag list.

### B4. Contract test — `showrunner/tests/test_segment_plan.py`

**Append** at end of file:

```python
def test_voice_tags_advertised_in_show_voice_are_all_stripped() -> None:
    """Pin the prompt-vs-regex contract: every audio tag the SHOW_VOICE
    prompt advertises MUST be stripped by _VOICE_CONTROL_TAG_RE.

    Without this test, the lists drift (as they did with [deadpan]
    before 2026-05-28). The drift is invisible until live: TTS plays
    the tag, word_tracker mis-aligns, cues fire on the wrong words.
    """
    import re as _re
    from showrunner.show_voice import SHOW_VOICE

    # Pull every "[…]" from SHOW_VOICE that LOOKS like a tag (single
    # words / short phrases). Skip explanatory `[N]` placeholders and
    # SHAPE-guide `[State the claim]` style examples.
    candidates = _re.findall(r"\[([a-z][a-z\s]{1,18})\]", SHOW_VOICE)
    # Filter to plausible tags (lowercase words + 1-3-word phrases).
    advertised = {
        c.strip().lower()
        for c in candidates
        if _re.match(r"^[a-z]+(?:\s+[a-z]+)?$", c.strip().lower())
    }
    assert advertised, "SHOW_VOICE should advertise at least one tag"

    leaked: list[str] = []
    for tag in sorted(advertised):
        sample = f"hello [{tag}] world"
        stripped = strip_voice_control_tags(sample)
        if tag in stripped.lower():
            leaked.append(tag)

    assert not leaked, (
        f"SHOW_VOICE advertises {leaked} but _VOICE_CONTROL_TAG_RE in "
        f"segment_plan.py doesn't strip them. Add to the regex or stop "
        f"advertising them — they leak into spoken_text and misalign "
        f"the word_tracker."
    )
```

This is the load-bearing test. It walks SHOW_VOICE at test time, extracts the tag library, and proves every advertised tag is strip-covered. Future PRs that add a tag to either side without the other will fail this test.

### B5. Verify

```bash
cd showrunner && uv run pytest tests/test_segment_plan.py -q
# expected: all tests green

# Also quickly run the full suite to make sure nothing else regressed:
cd showrunner && uv run pytest -q | tail -3
```

---

## Part C — Optional polish (~2 min)

These are nice-to-haves that don't affect correctness but improve future maintenance.

### C1. `showrunner/showrunner/show_voice.py` — version header

Add a one-line marker at the top of the new tag block so future edits know there's a contract test pinning this:

```
VOICE-CONTROL TAGS — up to TWO per scene to vary delivery. (Pinned by
test_voice_tags_advertised_in_show_voice_are_all_stripped — every tag
listed below MUST also be in _VOICE_CONTROL_TAG_RE.) Never in the first
three words. Never inside a cue anchor.
```

### C2. Optional: update the existing test_segment_plan.py example

The existing `test_strip_voice_control_tags_leaves_unknown_brackets_alone` test on line 97-98 uses `[beta]` (unknown) and `[curious]` (known). After Part B's expansion, you might want to add a `[deadpan]` or `[gasps]` example to that test for richer coverage:

```python
def test_strip_voice_control_tags_leaves_unknown_brackets_alone():
    assert strip_voice_control_tags(
        "Look at [beta] builds. [curious] Weird. [deadpan] So weird. [gasps] huh."
    ) == "Look at [beta] builds. Weird. So weird. huh."
```

---

## Apply order (recommended)

1. **Apply Part A only.** Run tests. Confirm green. This is the bug fix; SHIP IT independently if you want minimum scope.
2. **Apply Part B.** Run tests. Confirm green. This is the library expansion + drift-prevention contract test.
3. **Skip or apply Part C.** Cosmetic / educational only.

**Each part is independently committable** with a clean test result.

## Conflict surface

If you apply this while the other session is editing `llm_scene_planner.py` (heavy edits today), you'll see a conflict on the two voice-tag lines. Resolution is straightforward (their changes are elsewhere in the file). The other three files (`segment_plan.py`, `show_voice.py`, `test_segment_plan.py`) are relatively low-traffic — should apply cleanly.

## Sanity check before applying

Before changing anything, confirm the current state matches what this patch assumes:

```bash
cd /Users/ularkimsanov/Desktop/live-streamer

# Expect: the regex line with deadpan NOT in it
grep -n "deadpan" showrunner/showrunner/segment_plan.py | head -3
# Expected output: NOTHING (current state has no deadpan in the regex)

# Expect: SHOW_VOICE advertises [deadpan]
grep -n "deadpan" showrunner/showrunner/show_voice.py
# Expected output: line 37-ish with [deadpan] in the voice-tags sentence

# Expect: reactive prompt has its own (different) voice-tag list
grep -n "voice-control tag" showrunner/showrunner/llm_scene_planner.py
# Expected output: lines 173-174 with the [laughs], [sighs]... list
```

If these don't match what's described above, the prompts have moved since this patch was written — re-read the relevant sections and adjust the diffs.

---

## What this patch does NOT do (deliberately)

- **Doesn't add Tier 3 tags** (`[shouts]`, `[long pause]`, etc.) — those are sparing-use; add later if Tier 1+2 lands well.
- **Doesn't try to merge `STABLE_SYSTEM_PROMPT` and `EPISODE_AUTHOR_SYSTEM_PROMPT` further** — they have legitimately different output formats (`authored_shots` vs `chunks`). Just consolidates the voice-tag list.
- **Doesn't change `CHAT_ACK_SYSTEM_PROMPT`** — that prompt doesn't currently mention voice tags. Leave it alone.
- **Doesn't change the transition prompts** in `episode_transitions.py` — they inherit SHOW_VOICE indirectly; the new tag library applies automatically.
- **Doesn't ship the per-tag effectiveness measurement** — would need a live A/B test (manual: emit one episode with `[exasperated]` and one without, judge by ear). Manual operator decision.

---

## Why this matters for 24/7 operation

This patch is **load-bearing for show quality**, not for survival:

- Survival: the show works fine without these tags (it does today). Crashing wouldn't happen.
- Quality: with the expanded library, the host's delivery has more range. Less monotone. More natural pauses. More distinct reactions.

7-day-run impact: viewers tune out faster on monotone delivery. The bouncer persona NEEDS the deadpan + sarcastic + exasperated palette to land. This is the difference between "neat technical demo" and "actually entertaining."
