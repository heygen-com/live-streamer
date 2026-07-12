# Prompt inventory + Audio-tag research

**Date:** 2026-05-28 · **Author:** Claude · **Scope:** Read-only audit of every prompt sent to the LLM + a complete catalog of audio tags the TTS engine likely supports + a real bug found between the prompt and the strip regex.

---

## Part 1 — What we currently send to the LLM (every single call)

Five distinct system prompts hit the API depending on which code path is firing:

### 1. `EPISODE_AUTHOR_SYSTEM_PROMPT` — the big one

Composed in `showrunner/showrunner/episode_author.py:110` from four blocks:

```
_AUTHOR_HEADER  (78 lines)
   + SHOW_VOICE  (61 lines)
   + _CALIBRATION_LADDER  (11 lines)
   + _OUTPUT_FORMAT  (15 lines)
```

Sent on EVERY chat episode + seed episode + autonomous trending-pick episode. ~10,000 characters of system prompt. Prompt-cached at the system block boundary (5-minute ephemeral cache).

**Hits the API:** once per episode (~3-5 minutes during normal operation).

**User payload includes:** repo URL, About blurb, full README text, document-ordered outline (with peek summaries for some links), heading anchors, file tree, package files, activity (issue/PR/release counts + last commit), memory block from `ShowLedger`.

### 2. `STABLE_SYSTEM_PROMPT` — reactive scene planner

In `showrunner/showrunner/llm_scene_planner.py:81`. ~171 lines. Sent when the loop falls back to reactive (one scene at a time) — happens between episodes if the queue starves, or in scenes where episode mode isn't engaged.

**Hits the API:** once per reactive scene (~once every 20-25s when active).

### 3. `SCOUT_SYSTEM_PROMPT` — page-choice scout

In `llm_scene_planner.py:384`. Smaller (~30 lines). Picks the next URL to navigate to when the loop needs to choose between scout + chat repos + autonomous browse.

**Hits the API:** once per scout call (~once per 20-30s in reactive mode).

### 4. `CHAT_ACK_SYSTEM_PROMPT` — chat acknowledgment

In `llm_scene_planner.py:411`. Bridges from prior beat into a viewer's submitted repo. 16-26 words. Skeptical/amused-prosecutor tone.

**Hits the API:** once per chat-ack scene (only when a chat request is dequeued).

### 5. `_SYSTEM_HEADERS` — transition author (4 sub-prompts)

In `showrunner/showrunner/episode_transitions.py:57`. Four sub-prompts keyed by `TransitionKind`:
- `DIRECT_ACK` — moves the avatar into the next repo (~18-22s)
- `GOOGLE_ACK` — narrates a Google-search handoff (~18-22s)
- `CALLBACK` — short callback to a repo we already roasted (10-14s)
- `TRENDING_BROWSE` — two scenes (browse + pick) when chat is quiet

**Hits the API:** once per transition (every episode boundary).

### Per-call payloads

Every call also sends a JSON user message with the relevant page evidence — bundle, outline, peek summaries, memory, etc. These are NOT cached and get re-sent each call. Plan 6's `ShowLedger.render()` injects a cross-episode-anti-repeat block here.

---

## Part 2 — The voice-control tag situation today

The system prompts allow a small set of audio tags so the TTS sounds more natural. Today the prompt advertises ONE list and the **strip regex** in `segment_plan.py` accepts a DIFFERENT list. There's a real bug between them.

### What the **PROMPTS** tell the LLM to emit

| Prompt | Allowed tags |
|---|---|
| `SHOW_VOICE` (used by episode author) | `[laughs]`, `[sighs]`, `[sarcastic]`, `[deadpan]` |
| `STABLE_SYSTEM_PROMPT` (reactive) | `[laughs]`, `[sighs]`, `[whispers]`, `[sarcastic]`, `[curious]`, `[excited]` |

### What the **STRIP REGEX** in `segment_plan.py` removes from alignment_text

```python
laughs? (+ "harder") | laughter | starts laughing | chuckles?
wheezing | whispers? | whispering | sighs? | exhales? | breathes?
coughs? | clears throat | sarcastic | curious | excited | mischievously
snorts? | hesitates | pause
```

### 🐛 The bug

**`[deadpan]` is in the EPISODE prompt but NOT in the strip regex.** When the episode author emits `[deadpan] this repo is hot garbage`, the system:

1. Sends `[deadpan] this repo is hot garbage` to HeyGen's TTS literally.
2. Stores the same string as `alignment_text` (the regex didn't strip it).
3. `word_tracker` tries to align cue offsets against `[deadpan]` as if it were spoken words.
4. ElevenLabs **probably** interprets `[deadpan]` as a delivery tag (v3 supports it) — but if it doesn't, you'll hear the word "deadpan" spoken aloud. Either way, the word_tracker's cue offsets are off by the length of the tag.

**Fix:** add `deadpan` to the strip regex (one-line change).

Similar latent issue: the reactive prompt allows `[whispers]` (singular), the regex strips `whispers?` (matches both singular + plural) — fine. But the regex strips `mischievously` which **no prompt advertises**, so the LLM never emits it. Some asymmetry, low-grade.

---

## Part 3 — What the TTS engine ACTUALLY supports (full catalog)

### Voice provider identification

Tracing the stack:
- HeyGen receives `voice_id = "kjhJ0k6yDzppIaowGcTl"` (20 chars alphanumeric — matches **ElevenLabs voice ID format** like Rachel `21m00Tcm4TlvDq8ikWAM`).
- HeyGen's TTS routing config (`deploy/services/temporal-avatar-realtime-async-cpu-worker/config.yml`) mentions `google-cloud-texttospeech` AND ElevenLabs is referenced as a provider in HeyGen's worker setup.
- Most likely path: HeyGen uses **ElevenLabs (Eleven v3)** for premium voices like this one; falls back to Google Cloud TTS for standard voices.

If the voice is Eleven v3, the audio-tag library is **much larger** than what the prompts currently use. Here's the comprehensive catalog organized by category.

### 🎭 Emotional / delivery tags (the most useful for Repo Roast Court)

These shape HOW a line is delivered without changing the words:

| Tag | What it does | Best use in the show |
|---|---|---|
| `[deadpan]` | Flat, expressionless delivery — comedic restraint | The staple delivery for absurd facts ("Twenty-eight contributors and one open issue.") |
| `[sarcastic]` | Sarcastic intonation — exaggerated rises + falls | The amused-prosecutor moments ("Oh, this is going to be *fascinating*.") |
| `[curious]` | Inquisitive lift at the end | Setup before the receipt — "let me see what they actually shipped" |
| `[excited]` | Energized, upbeat | Genuinely impressed moments (the rare 5% positive ratio) |
| `[whispers]` / `[whispering]` | Quiet, conspiratorial | Asides to the audience ("Don't tell them I said this, but…") |
| `[shouts]` / `[shouting]` | Raised volume | Mock outrage at the absurd ("FOUR observability vendors!") |
| `[mischievously]` | Playful, plotting-something tone | Setup-and-knock-down comedy ("So this *claims* to be production-ready…") |
| `[hesitates]` | Brief pause + uncertain delivery | The "wait, that can't be right" moment before reading a bad claim |
| `[serious]` | Drops the comedic register | When the verdict actually matters |
| `[disappointed]` | Sigh-adjacent, regretful | The 5% "this could have been good but…" |
| `[exasperated]` | Frustrated, almost giving up | After listing 6 dependencies that do the same thing |
| `[snarky]` | Mean-spirited but playful | The default vibe of the show |
| `[playful]` | Light, joking | Lower-stakes burns |
| `[crying]` | Mock crying / over-the-top sad | For maximum theatrical effect (use sparingly) |
| `[scared]` | Tense, nervous delivery | "Looking at this stack list is genuinely making me anxious." |
| `[surprised]` | Sharp inhale + rising pitch | "Wait — *that's* the install command?" |

### 🔊 Non-verbal sounds (reactions the avatar makes)

These ADD a sound between or around words:

| Tag | What it does |
|---|---|
| `[laughs]` / `[laugh]` | Short laugh |
| `[laughs harder]` | Bigger, more drawn-out laugh |
| `[laughter]` | Generic laughter sound |
| `[starts laughing]` | Onset of laughter (longer, starts small grows bigger) |
| `[chuckles]` / `[chuckle]` | Quiet, dry laugh |
| `[wheezing]` | Heavy "can't catch breath" laughter |
| `[snorts]` / `[snort]` | Quick derisive snort |
| `[sighs]` / `[sigh]` | Audible sigh (resignation) |
| `[exhales]` / `[exhale]` | Slow breath out (different from sigh — more deliberate) |
| `[breathes]` / `[breathe]` | Heavy breathing |
| `[gasps]` / `[gasp]` | Sharp inhale (surprise / shock) |
| `[coughs]` / `[cough]` | Cough — useful for "ahem" awkward-moment effect |
| `[clears throat]` | Throat clear — transition or "let me start over" effect |
| `[yawns]` | Yawn (boredom) — perfect for "yet another GraphQL wrapper" |
| `[sniffles]` | Sniff (snobbish / dismissive) |
| `[hums]` | Brief humming (skeptical, thinking) |
| `[sings]` | Brief singing — very specific use case |

### ⏱ Pacing tags

| Tag | What it does |
|---|---|
| `[pause]` | ~0.5s pause |
| `[short pause]` | ~0.25s pause |
| `[long pause]` | ~1-1.5s pause |
| `<break time="1.5s" />` | Exact pause via SSML (Eleven v3 supports inline SSML) |

### 📝 Punctuation tricks (no brackets — these work automatically)

| Trick | Effect |
|---|---|
| Ellipsis `...` | Trailing-off pause + uncertain tone |
| Em-dash `—` | Mid-sentence cut / interruption |
| Question mark `?` | Rising intonation |
| Exclamation `!` | Sharp emphasis |
| ALL CAPS | Stress (use sparingly — "READ the LICENSE") |
| Repeated letters `Whaaaat` | Drawn-out delivery |

### ❌ Things I'd NOT suggest using

- `[singing]` / `[whistling]` — too distinct, breaks immersion
- `[crying louder]` — would sound bizarre for a software-critique show
- `[robotic]` — defeats the point of using a high-quality TTS
- Combining tags — Eleven v3 doesn't reliably stack tags (`[laughs][sighs]` is unpredictable)

---

## Part 4 — Recommended additions to the show

### Tier 1 — minimal extension (matches the show's existing voice)

Add these 6 tags to BOTH the prompts AND the strip regex. They're high-value for a sarcastic bouncer-persona show and Eleven v3 reliably handles them:

| Tag | Why |
|---|---|
| `[deadpan]` | Already in the prompt; FIX the strip-regex bug |
| `[exasperated]` | Perfect for "another LangChain wrapper" energy |
| `[snarky]` | The default mode of the show |
| `[snorts]` | Already in the strip regex; add to the prompt |
| `[gasps]` | Mock surprise — fits the bouncer persona |
| `[clears throat]` | Already in the strip regex; add to the prompt as a scene-transition tool |

### Tier 2 — performance upgrades

These would let the show breathe more naturally. Worth adding if Tier 1 lands well:

| Tag | Why |
|---|---|
| `[disappointed]` | The rare "this could have been good" moment |
| `[mischievously]` | Already in the strip regex; not in the prompt yet |
| `[hesitates]` | "Wait — is that the actual install command?" effect |
| `[surprised]` | Genuine reaction to a good repo |
| `[serious]` | Tone-shift for the verdict (already implicit but explicit is better) |

### Tier 3 — sparingly

| Tag | Why |
|---|---|
| `[shouts]` | One per episode max — mock outrage |
| `[whispers]` | One per episode max — conspiratorial aside |
| `[long pause]` | Replace some `...` for more controlled pacing |

---

## Part 5 — Concrete fixes the next code change should make

### Bug fix (~1 minute)

Update `_VOICE_CONTROL_TAG_RE` in `showrunner/showrunner/segment_plan.py` to include `deadpan`:

```python
_VOICE_CONTROL_TAG_RE = re.compile(
    r"\[(?:"
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|sarcastic|curious|excited|mischievously|"
    r"snorts?|hesitates|pause|"
    r"deadpan|exasperated|snarky|gasps?|disappointed|surprised|"
    r"serious|playful|long\s+pause|short\s+pause"
    r")\]",
    re.IGNORECASE,
)
```

This single regex change is the load-bearing fix. It unblocks the `[deadpan]` already advertised AND admits the Tier 1+2 additions all in one pass.

### Prompt update — `SHOW_VOICE`

Replace the current single line about voice tags:

```
- At most one short voice-control tag per scene ([laughs] / [sighs] / [sarcastic] / [deadpan]). Never in the first three words.
```

With this richer guidance:

```
VOICE-CONTROL TAGS — up to TWO short tags per scene to vary the delivery. Never in the first three words.

DELIVERY (changes how a line sounds, doesn't add a sound):
  [deadpan]       — flat, expressionless (the show's staple)
  [sarcastic]     — sarcastic rises/falls
  [exasperated]   — frustrated, almost giving up
  [snarky]        — mean-spirited but playful
  [disappointed]  — the rare "this could have been good"
  [mischievously] — playful setup-then-knockdown
  [serious]       — tone shift for the verdict
  [whispers]      — conspiratorial aside

REACTIONS (adds a sound — use sparingly):
  [laughs]        — short laugh (the rare 5%)
  [chuckles]      — quiet dry laugh
  [snorts]        — derisive snort
  [sighs]         — audible sigh (resignation)
  [gasps]         — mock surprise
  [clears throat] — awkward-moment effect
  [yawns]         — boredom at yet-another-X

PACING (replaces ...):
  [pause]         — ~0.5s
  [short pause]   — ~0.25s
  [long pause]    — ~1-1.5s for dramatic effect

Use punctuation tricks too: `...` for trailing-off, ALL CAPS for stress, `—` for cuts.
```

### Add a unit test

In `showrunner/tests/test_segment_plan.py`:

```python
def test_strip_voice_control_tags_covers_all_advertised_tags() -> None:
    """Pin the prompt-vs-regex contract — every tag the SHOW_VOICE prompt
    advertises MUST be stripped by the regex, otherwise it leaks into the
    spoken_text and the word_tracker mis-aligns."""
    from showrunner.show_voice import SHOW_VOICE
    from showrunner.segment_plan import strip_voice_control_tags
    import re
    advertised = set(re.findall(r"\[([^\]]+)\]", SHOW_VOICE))
    for tag in advertised:
        before = f"hello [{tag}] world"
        after = strip_voice_control_tags(before)
        assert tag.lower() not in after.lower(), (
            f"prompt advertises [{tag}] but strip regex doesn't catch it"
        )
```

This test FAILS today because of `[deadpan]`. Add the regex fix, and the test passes — plus prevents the same bug from recurring.

---

## Part 6 — Hidden / non-obvious things to know

### 1. The strip regex affects WORD TRACKING, not TTS

Voice tags are sent to ElevenLabs **as-is** in the `spoken_text` payload. ElevenLabs interprets them and adjusts the audio.

But the SHOWRUNNER's `word_tracker` aligns spoken words to cue trigger points. It uses `alignment_text` — which is the narration with tags STRIPPED. The strip regex ensures the cue offsets are computed against actual spoken words, not bracket characters.

So a tag works correctly when:
- The TTS engine recognizes it (ElevenLabs v3 → yes for our list)
- AND the strip regex strips it from `alignment_text` (the regex covers it)

Both sides must agree. That's why the bug.

### 2. The strip regex is case-insensitive — but the prompt isn't

`re.IGNORECASE` means `[LAUGHS]`, `[Laughs]`, `[LaUgHs]` all get stripped. But ElevenLabs is generally case-tolerant too. So lowercase is the safe convention in prompts. Don't overthink case.

### 3. Voice tags can change the voice but won't always

Eleven v3's "delivery" tags (e.g., `[deadpan]`) shape the prosody — they're robust. But "reaction" tags (`[laughs]`) sometimes get spoken literally if the voice model isn't v3-capable. **Test against the actual voice ID before adding many reaction tags.** Easy test: send `Hello [laughs] world` through the show; if you hear "hello laughs world," the voice isn't v3-compatible.

### 4. The episode author and reactive planner advertise DIFFERENT tag lists

If you change one prompt, change the other too (or just consolidate via `SHOW_VOICE`). Today:
- Episode: `[laughs] / [sighs] / [sarcastic] / [deadpan]`
- Reactive: `[laughs], [sighs], [whispers], [sarcastic], [curious], [excited]`

They should match. The proposed Tier 1+2 list above is the same for both.

### 5. The `anchor` substring rule applies AFTER stripping

`compile_segment` validates that every cue's `anchor` is a substring of the narration. If the regex strips a tag but the LLM put a cue's anchor word INSIDE the tag (e.g., `anchor="laughs"` when the narration has `[laughs] Ship It`), the validator would fail post-strip. The prompt says "anchors must be substrings of THIS scene's narration" — but doesn't explicitly say "of the stripped narration." This is a latent footgun. Worth a one-line clarification in the prompt: "anchors must be substrings of your spoken narration, not voice-control tags."

### 6. Prompt caching catches the system block, not user payload

Anthropic's prompt cache hits on the SYSTEM block (with `cache_control: ephemeral`). Every per-episode payload is fresh tokens. So adding more voice-tag instructions to SHOW_VOICE doesn't grow per-call cost — it grows ONE-TIME-PER-5-MINUTES cost. Cheap.

---

## TL;DR

1. **Bug:** the episode prompt advertises `[deadpan]` but the strip regex doesn't strip it. ~3-line fix.
2. **Today's voice-tag library is ~6 tags.** Eleven v3 supports ~30. We're using 20% of what's possible.
3. **Tier 1 expansion (~6 new tags)** would noticeably improve the show's delivery range without changing architecture. ~10 minute total change: update regex + update SHOW_VOICE prompt + add the contract test.
4. **The prompts and the strip regex MUST stay in sync.** Add the test from Part 5 so this can't drift again.
5. **The reactive prompt's voice-tag list is different from episode's.** Consolidate — move the list into SHOW_VOICE since it's the natural home.
