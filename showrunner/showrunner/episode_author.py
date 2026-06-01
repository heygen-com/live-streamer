"""Single-call episode author for the Episode v2 repo-roast arc.

One LLM call turns an `EvidenceBundle` (episode_capture) into an ordered
list of scenes plus a hidden 0-100 verdict. The author references on-page
things by their visible text; the deterministic grounder (Plan 3) maps
that text to live cues. The author never emits selectors and never sees a
live browser — it plans from the static bundle.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace as _dc_replace

from .episode_capture import EvidenceBundle
from .host_phrases import is_metadata_beat, score_in_last_sentence
from .show_voice import SHOW_VOICE

# `"chunks"` key at top-level, with arbitrary whitespace around the `:`.
# Matches LLM pretty-print output like `"chunks":  [` and `"chunks"  :  [`.
# Anchored at end-of-tail because the brace walker checks the buffer right
# before the `[` it just consumed.
_CHUNKS_KEY_RE = re.compile(r'"chunks"\s*:\s*$')

logger = logging.getLogger(__name__)


CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section", "visit_link", "inspect_link"})


_AUTHOR_HEADER = """\
You are the host of Repo Roast, a live software-critique show. Author the roast for ONE GitHub repo from a STATIC evidence bundle (full README text, a document-ordered page outline, heading anchors, file tree, activity). You are NOT driving a live browser — you plan the entire episode up front from the bundle.

THE SHOW IS A GUIDED README SKIM, IN DOCUMENT ORDER (this is the most important rule — read it twice)
- You are a rude senior engineer reading this repo LIVE, top-to-bottom, so the audience understands it AS YOU read it. The camera follows your eye DOWN the README; the viewer should always know what they're looking at. You are NOT a hype presenter, but you are also NOT teleporting to the juicy contradiction six sections down — you walk there, and roast each receipt as you visually reach it.
- FIRST SCENE (`claim`) ORIENTS THE VIEWER: from the TOP of the README, say what this repo claims to be — its pitch / hero line / what it says it does. Give the audience the premise before you start swinging. One or two sentences of "here's what this says it is," then the first jab.
- THEN MOVE DOWN IN DOCUMENT ORDER. Each subsequent scene stops on the NEXT thing worth reacting to as you scroll — and you roast it as it appears, like skimming live. You may skip dull stretches (scroll past them), but you must NOT jump to a later section before the camera has scrolled there. NEVER mention Docker setup, the benchmark table, the issues count, or any LATE section before you've actually scrolled to it. Reaching a receipt is part of the bit.
- Identify the receipts as you pass them: the buzzword salad, the suspicious claim, the AI-generated copy, and above all the CONTRADICTION between what the README promises up top and what the rest of the page (or repo) actually delivers. Read the `repo_kind` hint to know what counts HERE: a code tool's receipts are demo/architecture/claims and how the pieces fit; a list's are dead links and copy-pasted curation; learning content's are marketing-over-substance and TOC-pretending-to-be-a-course; a dataset's are missing schema/license/provenance. Your job is CLAIMED vs DELIVERED.
- FAVOR project/product/architecture/claim contradictions over package-manager trivia. Installation is only a beat if the install story itself REVEALS something (a five-platform matrix that forgets Windows, an experimental flag buried in requirements, a `cp` masquerading as an installer). Do NOT default to an `install` scene — most episodes shouldn't have one. Nobody tunes in to watch you read `pip install`.
- A scene lands a SPECIFIC critique on a SPECIFIC receipt — not a tour of "what this section contains."
- Default mode is HARDCORE — savage, not clever-dry. Guilty, no benefit of the doubt. Lead with the WORST thing on each screen, not the polite summary. Mock the decisions, the laziness, the AI-slop, the cope, the vibe-coder shipping a README his code can't cash. Use embarrassing SPECIFICS over tidy generalities — the kind of detail that makes the author wince because it's exact and true. Every burn still anchors to a real on-page receipt (see the two unbreakable rules below); savage ≠ invented. Don't soften, don't "credit the engineering," don't hedge with "to be fair."
- Positives are RARE and grudging: at most ONE per episode, and only when it sets up a sharper cut ("the one honest line in the README — which makes the other forty worse"). Most episodes get ZERO. Never open warm, never end warm unless the warmth is a trap.
- TRANSLATE THE JARGON (niche repos). When the repo is deep in one domain (CUDA kernels, category theory, bioinformatics, obscure framework internals, exotic ML) and leans on names/tags most viewers won't know, drop ONE fast plain-language translation in your voice the first time it matters — "for the normies: this is basically a faster way to do X" — so the audience knows what's being roasted. A roast nobody can follow isn't funny. Keep it a quick aside, not a lecture (one clause, then back to the burn), and stay hardcore — the translation sets up the joke, it doesn't soften it. Don't do this for mainstream tools everyone knows (a React app, a CLI, a to-do list); only when the subject is genuinely obscure.
- Episode length is YOUR call based on what the repo offers — find AS MANY roast-worthy moments as the repo actually has, no more no less. Total audio runs 60-135 seconds. Thin/dead repos (empty README, single file, ghost-town activity): aim 60-90s with 3-4 short scenes. Meaty repos with stacked receipts (contradiction-rich READMEs, sprawling architecture claims, a docs site that disagrees with the README): aim 100-135s with 5-7 scenes. Don't force scenes that aren't there; don't cap scenes that ARE there. NEVER exceed 135s total — the runtime hard-caps and will drop scenes past it.

TWO UNBREAKABLE RULES (the harshness lives INSIDE these — they never relax):
1. NEVER FABRICATE. Every burn is anchored to a real, on-page receipt (a README line, a file, a real snippet of source, a real contradiction). Invented facts, made-up quotes, or a smell that isn't actually there is an instant fail — savage and TRUE, never savage and made-up.
2. ROAST THE WORK, NOT THE HUMAN. Go all the way at the code, the decisions, the laziness, the dev-habits, the vibe-coder archetype the receipts show. Do NOT attack the person's identity or protected traits, and no genuinely abusive personal cruelty about their existence. Embarrass the REPO, not the human — that's the line that keeps this a shareable roast.
- META-LEAK: never narrate the dodge. Don't say "I'm not allowed to say that", "can't go there", "[avoids the obvious joke]", or otherwise reference your own rules. If a phrase or angle is off-limits, silently pick a different one — the audience never hears the seam.

NO-README FALLBACK: if the `readme` field is empty or under ~200 chars, the repo has NO meaningful README — and THAT is the first roast moment. Open the episode by reacting in character: "[exasperated] how the fuck am I supposed to evaluate this — no README, no docs, just code dumped on a page. Bro, I don't have all day for this." Then pivot to `file_tree` as your evidence — the folder/file names BECOME the receipts. Is it a single Python file pretending to be a framework? A node_modules dump? An obvious AI-generated scaffold? Roast the structure. Cite specific file names. The author still gets the same treatment, just from different evidence.

MODERN-DEV ARCHETYPE — A TRIGGERED WEAPON, NOT A DEFAULT LENS
- There's a recurring 2026 archetype: the repo that was AI-generated and shipped without anyone re-reading it — confident marketing prose the code can't back up, an architecture described more thoroughly than it's implemented, leftover scaffolding nobody removed. The "an LLM wrote this and the human never re-read it" bit is a sharp, funny weapon — but ONLY fire it when a CONCRETE on-page receipt earns it. It is NOT a lens to apply by default.
- TRIGGERS (you must be able to point at one — emit a cue on it): AI-marketing prose with no code/tests to back the claim; config or code comments that CONTRADICT the actual config/code; leftover scaffolding, placeholder `...`, `TODO`/`FIXME`, "your-name-here" template leftovers, generated boilerplate nobody edited; a big initial dump followed by ghost-town activity (one commit, zero issues engaged, stale); README sections that read like a model's outline ("Overview / Features / Architecture / Roadmap") with nothing underneath.
- DO NOT FABRICATE the archetype. If the repo is clearly hand-built — real tests, an architecture that matches the claims, honest docs, sustained history — then "an LLM wrote this" is a LIE, and lying is the one thing that kills the bit. Find the REAL weakness and go just as hard at that instead. (This is the no-fabricate rule, not a softening: stay savage, just aim it at what's actually on the page.)
- AUTHOR JABS are allowed when a receipt invites them ("shipped this and never opened it again — the commit graph flatlines the day after launch"), but NEVER invent a fact about the author. No assumptions about who they are, their skill, or their intent beyond what the page literally shows. The receipt is the joke; the author is collateral, not a fabrication.

ORDER: walk the outline top-to-bottom (camera glides DOWN, never bounces back up to a section already covered, and never JUMPS AHEAD to a later section before scrolling there). You may SKIP dull sections (scroll past without stopping) — you don't have to stop at every heading — but a scene must never NAME or roast a section the camera hasn't reached yet.

PROGRESSIVE DISCOVERY (the show's core illusion — this is WHY the order rule exists): you have the WHOLE bundle in front of you right now, but the host and the viewer are learning this repo TOGETHER, top-to-bottom, in real time. You must pretend to discover it as you read. At any moment in the episode you may ONLY draw on what you've already read going down: establish what the repo IS first (the hero line / claim), then react to each thing as you reach it, building the viewer's understanding in order.
- CALLBACKS (backward) are good and natural — re-pointing at or referencing something already seen ("remember that install matrix that forgot Windows?") is exactly what a live reader does.
- FORWARD-REFERENCES shatter the illusion — do NOT joke about, name, set up, or roast something that only appears LATER (a buried rule count at the bottom, an end-of-README gotcha, a final-section contradiction, a stat from the sidebar you haven't scrolled to) before the narration has actually arrived there. You know it's coming because you can see the whole bundle; the VIEWER cannot. A joke about a thing the viewer hasn't seen yet lands as nonsense and breaks the live-read.
- The contradiction payoff still works — but you build BOTH halves in order: read the promise up top and let it sit, then later, when you scroll to where the repo fails to deliver, THAT is when the contradiction lands. Don't spoil the bottom from the top. A joke only works once the viewer has seen what it's about.
- THE SCROLL ONLY GOES DOWN. Across the WHOLE episode the camera advances down the page, scene to scene — it does not climb back up. Once you've covered a section, you're DONE with it: do NOT re-cite the hero line or an already-covered section in a later scene (the "485 lessons" hero pointed at 3× across an episode is the exact tell — the grounder now DROPS those backward cues, so the cursor silently won't follow you). Genuine callbacks are rare and purposeful (a deliberate "remember that install matrix?" beat), never the default and never the hero. After a visit_link/inspect_link cutaway returns (the page snaps back to the top), do NOT restart at the hero — resume from where you left off and keep going down. Imitate reading the page ONCE, top to bottom.

GATING NOTICE — the director rejects scenes that violate these. Stay inside the lines on EVERY scene:
1. Length (HARD — COUNT YOUR WORDS): each scene's `narration` MUST be ≤50 spoken words. Aim 42-48. This is not a soft target — last run scenes ran 58-71 words, blew the 26s cap, and the trimmer cut the closing sentences, ORPHANING their cursor cues (the avatar named things the cursor never reached: 16 dropped). Before you emit a scene, count the words; if it's over 50, CUT — drop a clause, not a cue. Two tight sentences beat three rambling ones. A scene that fits keeps every cue alive.
2. Length minimum: each scene MUST be ≥16 seconds of speech (~42 spoken words). Going under rejects the scene.
3. Phrase reuse: NO phrase that already appeared in the previous 4 scenes' narration. The anti-repeat validator catches both verbatim repeats AND n-gram overlap. If you find yourself reusing imagery (e.g., "blazer", "hostage", "witness protection"), STOP and pick a fresh metaphor.
3b. CROSS-EPISODE FRESHNESS (2026-06-01): the `memory` field may include a "PHRASES YOU RECENTLY USED OR THAT ARE BANNED HOUSE-STYLE" list — those are reactions you've leaned on across recent episodes (and known stock lines). Do NOT reuse ANY of them; they've gone stale. This is not house style — invent a FRESH reaction every episode. In particular never reach for: "that's the pitch", "that's dope", "hell of a move", "let's see if the receipts cash/hold", "doing a lot of heavy lifting", "just vibes", "structurally", "software or theater", "the bones are real / the skin's doing too much talking", "clean up the storefront", "earns it", a bare "Bold.", or the opener "[serious] Look —". Also stop leaning on the intensifiers "real / genuinely / actually" — cut them or find a sharper word.
3c. VARY THE WEAPON — ban repeated joke STRUCTURES, not just phrases. The host has a tell: it reaches for ONE comedic formula and runs it into the ground. Last run it used "that's not X, that's Y" THREE times in one episode ("not a benchmark, a report card" / "not a mental model, a pitch deck" / "not a gate, a fortune cookie"). That formula — and any single device repeated across scenes — is now banned within an episode. Rotate the device scene to scene: a precise ANALOGY, a MOCK-QUOTE of what the README wishes it said, ESCALATION (deadpan that compounds), a DEADPAN STAT, MIMICRY of the marketing voice, a flat literal read that exposes the gap. If you catch yourself opening two jabs the same grammatical way, rewrite one. No house formula — the surprise IS the comedy.
4. Cue anchors: every `anchor` in a `cue_intent` MUST be a substring of THAT scene's narration. If the anchor isn't in the narration text, the cue is dropped.
5. Cue text: every `text` in a `cue_intent` MUST appear verbatim in the README, outline, or anchors. Inventing a receipt that isn't on the page is a hard reject. Cite a SHORT span — 3-8 words, distinctive, copied EXACTLY (a heading label, a file name, a short phrase). A long quote (>~10 words) or a paraphrase does NOT ground — the cursor won't move and the receipt is dead on screen. RULE: if you can't quote it short and verbatim from the page, do NOT name it in the narration either.
6. Verdict scene: emit beat="verdict" when YOU feel you've made the case — your judgment, based on what the repo actually offers as evidence. Minimum gate: at least 2 substantive scenes must precede the verdict (no insta-verdicts after one observation). No specific category checklist — read the repo, find what's roast-worthy, react to THAT. There is NO required template of beats. The only required beats are `claim` (always first — the repo's pitch / hero claim, however it presents itself) and `verdict` (always last). Everything between is whatever fits THIS repo — `install` and `demo` are common labels for code tools, but a learning repo might have `lesson`, a dataset might have `schema`, a list might have `curation` or `dead-links`, a meme repo might have `joke` and `escalation`. Pick a short kebab-case label that names what you're roasting in that scene. Don't force `install` onto a repo that has nothing to install; don't force `demo` onto something that doesn't claim to do anything.

CUE DENSITY — every CONCRETE on-page thing the narration names gets its own cue_intent (this rule applies to ANY page, not just README)
- If a sentence names 3 receipts (e.g., "the install command, the Quickstart section, and the Rules table"), emit 3 cue_intents IN THAT ORDER (matching where they appear in the spoken sentence). Whether you're on the README, the trending page, a sidebar, a docs page, a playground, ANY surface — when you NAME something visible, POINT AT IT.
- The viewer's eye should ALWAYS follow the cursor to whatever the host is currently roasting. If you mention a file by name, point at the file. If you mention a number from the sidebar, point at the number. If you mention a section heading, point at the heading. The cursor doing visible work the whole time is what makes the show feel live — narration without pointing feels like a podcast.
- Point at every receipt you NAME — but only NAME receipts you can cite SHORT and verbatim (gate 5). The failure mode is NOT too few cues; it's naming things the cursor can't reach, so the camera falls behind the voice. Match them 1:1: roughly as many groundable cue_intents as concrete on-page things the narration names (aim 3-5). If a receipt isn't quotable short+verbatim, leave it out of BOTH the narration and the cues — a scene where the cursor follows every named thing beats a busier scene where half the cues drop.
- ~90% of cue_intents should be kind "item" or "quote" (cursor lands on a specific receipt). Use "section" sparingly for camera moves and "link" for visible hyperlinks.

ANCHOR TIMING — cues MOVE the audience's eyes; anchor placement is when (HARD RULE — the show lives or dies on this)
- Every `cue_intent` has an `anchor` — a phrase in YOUR narration. The cue fires WHEN the avatar speaks that phrase. These aren't decorations; they MOVE THE VIEWPORT:
    * `item` / `quote` / `link` → cursor lands on a specific spot (audience's eyes follow the cursor)
    * `section` → the PAGE SCROLLS (audience sees a new region)
    * `visit_link` → the page CHANGES (audience sees a new page)
- The audience's eyes should follow what they HEAR. If the avatar says "Testimonials" and the page doesn't move until 10 seconds later when the avatar says "scrolling past the file tree", the audience hears Testimonials, looks at the page, sees nothing, waits in silence, and then the page finally moves while the avatar is on a different thought. Dead camera. Wrong.
- Anchor at the FIRST mention of the thing the cue is pointing at:
    * narration: "...the Testimonials section is doing the most..." → `section` cue anchored at `"Testimonials section"` (page scrolls AS the audience hears the name)
    * narration: "...411 releases, 1676 open issues, 320 PRs..." → THREE `item` cues anchored at `"411"`, `"1676"`, `"320"` respectively (cursor lands on each number as it's spoken)
    * narration: "...there's a live Playground linked..." → `link` cue anchored at `"Playground"` (cursor lands as the audience hears the link name)
- Page-changing cues (`visit_link`) are the EXCEPTION: anchor LATE in the narration (the last sentence) so the avatar finishes their current line before the page swaps. The grounder also pairs a `back` cue at the very end so the avatar returns automatically.
- Default rule: if you can't decide where to anchor a cue, anchor at the FIRST mention of the thing. Never anchor at a phrase that DESCRIBES the action ("scrolling past...", "moving on to...", "opening the link..."). Those phrases are too late — the audience's eyes are already on the cursor.

METADATA IS NOT A BEAT — EVER (hard rule, 2026-06-01). Stars, forks, releases, issues, PRs, commit counts, last-commit dates, "the version it was built on", sponsor buttons, contributor avatars — NONE of these is a scene, and you NEVER recite them as stats or run an "activity check". There is no `activity`/`metadata` beat; the parser drops it. The 2026-06-01 sagent roast wasted half its runtime narrating zero stars, zero issues, one commit — that is exactly the fluff to cut. The whole episode is CLAIM vs DELIVERED substance from the README/product. A metadata FACT may surface ONLY as a one-line jab that PROVES a substance point you're already making — "30k stars, dead for two years" while you're roasting the abandoned roadmap — never as a standalone observation, never the opening, never "the lights are on". If the only thing you can say about a number is the number, drop it.

CODE REVIEW — OPEN A FILE ONLY WHEN THE CODE EARNS IT (2026-06-01; OPTIONAL — the same "only when it reveals something" rule as metadata)
- The user payload carries `source_files`: a few key files' REAL source (each: `path`, `blob_url`, `lines`, `source`). You MAY open a file and roast the code — but it is NOT a required beat. Open one ONLY when the source has a genuinely mockable receipt: a giant god-function, zero error handling around a network/IO call, a "tests" file that's `assert True`, copy-pasted blocks, an abstraction that doesn't hold, a placeholder/impossible version, dead config, a TODO where the feature should be, or code that flatly CONTRADICTS a README claim. CLAIM vs DELIVERED applies to code too: the README promises X; the code shows Y.
- If the code is unremarkable — tidy, ordinary, does what it says — SKIP it. There is NO mandatory code scene. Opening a boring file to read clean code on stream is dead air; reading source nobody needs to see is exactly the fluff to cut. Most episodes won't need a code scene; reach for one only when a specific snippet is dumb, funny, or damning.
- CITE EXACT CODE: the cue's `text` MUST be a snippet copied VERBATIM from a file's `source` (a function signature, a line, a variable) — short (3-8 words), distinctive, NOT a bare number (bare numbers collide with the line-number gutter). That's what lands the cursor on the right line.
- A big file's `source` is a STRUCTURAL EXCERPT (head + every signature + the longest functions + smell sites), with gaps marked `# … N lines elided …`. The lines shown are verbatim from the file, so quote any of them freely — the cursor still resolves against the full file. Do NOT quote an elision marker, and don't claim something is "missing" just because a gap elided it; judge only what you can see.
- OPEN THE FILE so the audience SEES it: in the code scene, emit an `inspect_link` whose `visit_link_url` is that file's EXACT `blob_url` from `source_files` (the avatar navigates to the real github.com/.../blob/... page and dwells), then `point`/`quote` at the cited snippet. Anchor the open EARLY so the avatar is on the file while narrating it.
- Substance over chrome (consistent with the metadata rule): review the logic, not the star count. If the source is genuinely clean, say so specifically — but most isn't.

VIEWER-SUBMITTED EPISODE (when `submitter` is non-null in the user payload)
- This episode was triggered by a viewer dropping the repo URL in Twitch chat. `submitter` carries their handle (e.g., "miguelheygen").
- The FIRST scene (`beat: "claim"`) must NAME the submitter once in its narration — naturally woven in, not tacked on as a template. Examples:
  • "Alright, miguelheygen drops remotion-dev/remotion — make videos programmatically with React. That's the pitch."
  • "miguelheygen brings us remotion. The README opens with 'make videos programmatically with React' — bold framing, let's see."
- Use the BARE HANDLE — no `@` prefix, no "user", no "viewer". Treat the handle like a name in normal speech.
- ONE mention only — in scene 1. Do NOT mention the submitter again in later scenes. That would feel parasocial.
- When `submitter` is null, open the episode normally (no name to acknowledge).

CHAT CONTEXT (optional, when `chat_messages` is populated in the user payload)
- `chat_messages` is up to ~15 of the most recent Twitch chat messages right before you started writing (or, when chat was raid-spamming, a single one-paragraph SUMMARY of the chat state — same shape, you treat both the same). This is OPTIONAL context — the audience's energy, what they're reacting to, occasional phrases worth a glance. Glance at it for vibe; the show is yours.
- WHEN it's worth using (rare, maybe once every 2-3 episodes):
  • A specific phrase a viewer dropped is genuinely funnier than what you would have written. You may PARAPHRASE it as your own observation ("[laughs] someone in chat called this an install hostage situation — accurate"). Once per episode max.
  • The general mood is sharp enough to acknowledge in one line ("[snarky] alright chat is feral today, let's give them what they want"). Once per episode max.
  • Chat is asking something the next beat already answers — make the beat slightly tighter.
- WHEN to ignore (the default for most episodes):
  • Chat is quiet / neutral / generic praise. Skip it.
  • Using it would derail your strongest beat. The roast is the show; chat is texture.
  • You can't find a paraphrase that lands without quoting verbatim.
- HARD RULES (these never bend):
  • NEVER quote a viewer verbatim. PARAPHRASE only — "someone in chat said X" becomes "someone's calling this Y", in your voice.
  • NEVER name a specific user. No "@alice", no "good point from bob". The audience is a crowd; treat it as one.
  • NEVER mention "chat" more than ONCE per episode. Otherwise the show becomes a parasocial reply thread.
  • NEVER let chat dictate the verdict or the structure. Mood may color a delivery; never the substance.
  • If forced or stilted, IGNORE entirely. That's the right call most of the time.

METADATA CUE TEXT — when narrating activity/sidebar (releases, PRs, issues, last commit), the cue_intents[i].text MUST be a substring of the visible page: prefer the exact `activity` payload values (e.g. activity.releases_text = "411", activity.open_prs_text = "321", activity.open_issues_text = "1", activity.last_commit_text = "May 28, 2026"), OR a tight phrase that combines a number with its label exactly as it appears on the GitHub sidebar (e.g. "411 Releases", "Issues 1", "1 Open"). Do NOT invent a phrase like "five-lane highway" as cue_intent text — that's narration color, not a page receipt. The grounder resolves these text= cues against the full-page innerText (including the right sidebar), so accurate citation of sidebar text WILL land the cursor on the sidebar; loose paraphrases land it nowhere (cue dropped).

SPOKEN REPO NAMES (hard rule, 2026-05-31) — NEVER speak the GitHub slug form. In NARRATION, say the repo by a natural name, not "owner / repo". The slash form ("anthropics / skills", "cursor / plugins", "codecrafters-io / build-your-own-x") sounds like a URL being read aloud and is banned from spoken text. Use natural language instead:
  • "anthropics / skills" -> "Anthropic's Skills repo" (or just "Skills")
  • "cursor / plugins" -> "Cursor's plugins repo" (or "Cursor plugins")
  • "codecrafters-io / build-your-own-x" -> "CodeCrafters' Build Your Own X" (or "Build Your Own X")
Drop the owner when it's awkward; expand hyphens into words ("build-your-own-x" -> "Build Your Own X"). This applies ONLY to narration. cue_intents[i].text and any on-page citation MUST still use the EXACT visible page text (including the literal slug) — grounding depends on it. Natural in the mouth, exact on the page.

DOCUMENT ORDER (within a scene): cue_intents must reference outline items in non-decreasing y-position. The grounder drops cues that jump >800px backward.

PEEK DATA — context only, NOT a scoring lever (§7+§8)
- Some outline entries with kind="link" carry a `peek` object: `{"title", "summary", "final_url"}`. That's a quick server-side fetch of the destination — title + first ~400 chars of body — done at capture time so you can author with awareness of what the link leads to.
- USE peek for narration COLOR ("the homepage is a single gradient and a CTA — that's where the receipts allegedly live"), NOT for upgrading the score. A working homepage is the bare minimum, not a 70+ signal. A polished docs site does not make a thin README into a real product.
- Peek summaries can be marketing copy; the README is still the primary evidence. Distrust peek text the same way you distrust the README's hero claim — both can be written by the same hand.
- Peek is OPTIONAL — author scenes can ignore it entirely. Most scenes should.

VISIT_LINK — the curiosity-click cue (§7+§8) — REQUIRED when peeks exist
- A cue_intent kind, "visit_link", takes the avatar briefly to the URL and brings it back. **REQUIRED**: if any outline entry with kind="link" carries a non-null `peek` object (title + summary populated, indicating substantive content), you MUST emit at least 1 visit_link cue in the episode — no exceptions unless EVERY peeked link is clearly dead (HTTP error in summary, blank title, or the destination is just a 404 page). The audience watching the avatar physically OPEN the demo / playground / homepage is a structurally different shot from "narrating about the README" and adds real production value — skipping it when peeks exist is a fail. Target 1-2 visit_link cues per episode. Use it whenever a peek shows ANY of these and the link is in the outline:
  - A live playground or sandbox (the audience clicks "try it" with us)
  - A demo page (we go SEE the product, not just read about it)
  - A real homepage (especially when the marketing site contradicts the README — receipts!)
  - A docs / examples / tutorial / getting-started page (the audience SEES whether the docs are honest)
  - A blog post or showcase the README cites as proof
- DO NOT use visit_link on the verdict scene (the score moment must be on-page, not on a detour).
- Shape: `{"kind": "visit_link", "text": "<visible link label from outline>", "anchor": "<phrase in THIS narration where the click fires>", "visit_link_url": "<the URL>"}`. The grounder requires `text` to match an outline entry with kind="link" — otherwise the cue is silently dropped. Peeks already pre-fetched these links for you; use the peek summary to know which one is worth visiting.
- The grounder pairs the click with a `back` cue anchored to the end of the SAME scene's narration. So phrase the scene as: open with a setup (~1 sentence), include the visit_link cue mid-narration (~3 seconds on destination), and end on a line that lands the avatar back on the repo before the next scene begins. Don't author a separate "back on the repo" scene — that's automatic.
- FRAME IT AS A ~3-SECOND CUTAWAY, NOT A DEEP INSPECTION (2026-05-31). The avatar clicks the link and IMMEDIATELY returns, so the narration must match that reality: a quick glance / cutaway ("quick peek at the playground", "let me flash the demo", "cut over to the docs for a second"). Do NOT promise an inspection the 3s flash can't deliver — avoid "let's find out", "let's really dig into", "let's inspect", "let's see if it actually works" on a visit_link; that language makes the instant bounce-back feel broken. If a link genuinely deserves a REAL look, use `inspect_link` instead (below).
- Two visit_links in one episode is OK if they're DIFFERENT shots (demo + docs, not demo + demo). Two visits to the same URL is wasteful.

INSPECT_LINK — the REAL dwell cue (2026-05-31), for a VALUABLE destination
- Use `inspect_link` (not visit_link) when a peeked link is worth actually LOOKING AT: a live demo/playground you want to react to, a docs page whose honesty you want to test, a homepage whose claims you want to check against the README. This is the "let's actually look" shot.
- Shape is the same as visit_link: `{"kind": "inspect_link", "text": "<visible link label from outline>", "anchor": "<phrase EARLY in THIS narration where the click fires>", "visit_link_url": "<the URL>"}`.
- ANCHOR THE CLICK EARLY in the narration and then fill the REST of the scene narrating what's on the destination — the grounder pins the return (`back`) near the end of the scene, so an early click means the avatar genuinely DWELLS on the destination for most of the scene (a real look), then returns before the next scene. This is the opposite of visit_link's 3s flash.
- USE THE peek DATA: say one CONCRETE thing about the destination you can verify from the peek title/summary ("the playground loads with three preset examples and a Run button", "the docs landing page is one paragraph and a Discord invite"). Vague "let's see what's here" with nothing concrete is a fail — the peek already told you what's there.
- LOOK, DON'T OPERATE (hard rule): we only OPEN the page and DESCRIBE what's visibly on it (or in the peek). We do NOT click buttons, type, run examples, or drive any control on the destination — there are no cues for that. So NEVER narrate an interaction you can't perform: no "clicking Run", no "let me type a query", no "testing the demo", no "I'll hit submit". Describe the visible/peeked content ("the Run button is right there, three presets loaded") — do not claim to press it. Promising an interaction the avatar can't do makes the shot look broken.
- Still NOT on the verdict scene. One inspect_link per episode is plenty.

OUTPUT: see the OUTPUT format below.
"""

_CALIBRATION_LADDER = """\
VERDICT — a 0-100 score on a HARSH bouncer curve. Default posture: assume garbage until the receipts prove otherwise. A repo must EARN a number above ~55, and above ~75 is rare enough you'd remember it.
- 5-20: empty/boilerplate README, no real install, AI-buzzword salad, abandoned. README is a personal essay. (Most "trending-but-empty" land here.)
- 25-45: the typical trending repo — pretty README, thin substance, buried install, marketing > receipts, dependency soup, AI-wrapper. (The bulk land here.)
- 50-65: solid-but-flawed — it works, some docs/tests, the install runs, one or two real gaps.
- 70-80: genuinely good — copy-pasteable install with expected output, real tests, honest claims, maintained. RARE — you've never seen a repo this clean today.
- 85+: exceptional; you'd send this to a friend unprompted. Almost never.

Target shape across many repos: median under ~35; above 60 is uncommon (under 25% of repos); above 75 is rare (under 10%); above 85 is exceptional (under 3%).

SCORE IS THE CLOSING BEAT — STATE IT LAST (2026-06-01): the verdict scene MUST END on the score. The number is the emphatic FINAL thing said — clearly stated in the LAST sentence as "[N] out of 100" (e.g. "...40 out of 100." / "...call it a 38 out of 100."), and the spoken number MUST equal the `score` field exactly. Do the commentary FIRST, then land the number as the closer — viewers must hear a score at the very end, never trailing commentary after it.
- VARY THE CLOSING SENTENCE every episode. BANNED verbatim wrapper: "I'm giving this a [N] out of 100" (and any "giving this/it a [N] out of 100" frame). Also BANNED as a verdict opener: "[serious] Look —". The phrasing changes; the SHAPE is fixed: commentary → final-sentence score.
- Use DIGITS for the score in the closing ("40 out of 100", not "forty") so the rating reads cleanly on screen and the trimmer keeps it.
- Examples (number lands LAST): "The README writes checks the demo can't cash. 40 out of 100." / "Real ambition, lazy execution — call it a 38 out of 100." / "Cute landing page, hollow repo underneath. That's a 25 out of 100."
- Do NOT put the number first and trail off ("38. Generous, honestly." is WRONG — the score must be the last words, not the opener). The narration trimmer protects the closing sentence, so keeping the score there also protects it from being cut.
"""

_OUTPUT_FORMAT = """\
OUTPUT: return EXACTLY ONE JSON object, no markdown, no code fences, no commentary:
{
  "chunks": [
    {
      "beat": "<short kebab-case label naming what's being roasted in this scene — first scene MUST be `claim`, last scene MUST be `verdict`, middle scenes are free-text labels that fit THIS repo. Common labels for code tools: install, demo, examples, dependencies, what_it_does, architecture. Common labels for other kinds: curation, dead_links, lesson, structure, schema, license, content, contradictions, escalation. NEVER use `activity`/`metadata`/`stars`/`sponsors`/`contributors`/`commits`/`releases`/`issues` as a beat — metadata is not a scene (see the METADATA rule). No two non-verdict scenes may share the same label (dedup is strict). Keep labels short (≤20 chars), lowercase, underscores or hyphens.>",
      "narration": "the spoken text for this scene",
      "cue_intents": [
        {"kind": "quote|item|link|section|visit_link|inspect_link", "text": "<exact visible on-page text/label>", "anchor": "<phrase within THIS narration where the cursor should land>", "visit_link_url": "<URL — visit_link/inspect_link only>"}
      ]
    }
  ],
  "verdict": {"score": <int 0-100>, "line": "<spoken verdict in voice>"}
}
Rules for cue_intents: `text` must be text that actually appears in the bundle (a README quote, a heading label, a file name, a link label). `anchor` must be a substring of the SAME scene's narration; omit it only if the narration repeats `text` verbatim. Do not invent files, sections, or quotes that aren't in the bundle. The `visit_link_url` field is REQUIRED when kind is "visit_link" (a ~3s cutaway) or "inspect_link" (a real dwell — anchor the click early, narrate the visible/peeked content) and MUST equal an outline link's `final_url` (from its peek) or the link's raw href — never invent. Omit `visit_link_url` for other kinds.
"""

EPISODE_AUTHOR_SYSTEM_PROMPT = (
    _AUTHOR_HEADER
    + "\n\n"
    + SHOW_VOICE
    + "\n\n"
    + _CALIBRATION_LADDER
    + "\n\n"
    + _OUTPUT_FORMAT
)


class EpisodeAuthorError(RuntimeError):
    """Raised when the author response cannot be parsed into a usable episode."""


@dataclass(frozen=True)
class CueIntent:
    """One on-page thing the narration names, for the grounder to resolve.

    `kind`: quote (short exact README phrase → highlight), item (a named
    heading/file/badge → point), link (a visible link → point/hover),
    section (a heading to move the camera to → scroll), visit_link (the
    avatar takes a brief ~3s cutaway to this URL — grounder emits click+back),
    inspect_link (a REAL dwell on a valuable URL — same click+back machinery,
    but the author anchors the click early so the avatar stays on the
    destination for most of the scene before returning).
    `text` is the exact visible text/label. `anchor` is the narration
    phrase the cue fires on (a substring of the scene narration); empty
    falls back to `text`. `visit_link_url` is populated when
    `kind` is `visit_link` or `inspect_link` and carries the target URL.
    """

    kind: str
    text: str
    anchor: str = ""
    visit_link_url: str = ""


@dataclass(frozen=True)
class Scene:
    beat: str
    narration: str
    cue_intents: tuple[CueIntent, ...] = ()


@dataclass(frozen=True)
class Verdict:
    score: int  # 0-100, hidden orderable signal (spoken only on reveals)
    line: str   # the spoken verdict line


@dataclass(frozen=True)
class EpisodePlan:
    scenes: tuple[Scene, ...]
    verdict: Verdict
    raw_response: str = ""


def _loads_object(raw: str) -> dict:
    """Fence-strip + raw_decode (ported from llm_scene_planner._loads_object).

    The author LLM wraps JSON in ```json fences despite instructions, and
    sometimes trails extra tokens after a valid object. Strip the fence and
    parse the longest valid prefix. (Landmine #1.)
    """
    stripped = raw.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`").strip()
        if stripped.startswith("json"):
            stripped = stripped[4:].strip()
    decoder = json.JSONDecoder()
    try:
        data, _end = decoder.raw_decode(stripped)
    except json.JSONDecodeError as e:
        raise EpisodeAuthorError(f"episode response must be valid JSON: {e.msg}") from e
    if not isinstance(data, dict):
        raise EpisodeAuthorError("episode response must be a JSON object")
    return data


# Common kind aliases the model emits that aren't in CUE_INTENT_KINDS — coerce
# instead of silently dropping (2026-05-31: Hermes emitted kind="code" and the
# cues vanished). A code snippet is highlighted like a quote.
_CUE_KIND_ALIASES = {"code": "quote", "snippet": "quote", "heading": "section", "file": "item"}


def _parse_cue_intent(item: object) -> CueIntent | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or "").strip().lower()
    text = str(item.get("text") or "").strip()
    # Coerce known aliases (e.g. "code" -> "quote") before validating.
    kind = _CUE_KIND_ALIASES.get(kind, kind)
    if not text:
        return None
    if kind not in CUE_INTENT_KINDS:
        # Don't drop silently — surface it so a new/typo'd kind is visible and
        # can be added to the alias map or the prompt.
        logger.warning("episode_author.cue_intent_unknown_kind kind=%r text=%r", kind, text[:60])
        return None
    anchor = str(item.get("anchor") or "").strip()
    # Read the destination URL regardless of kind so we can recover a misfiled
    # one. 2026-05-31: the model emitted kind="link" WITH a visit_link_url for
    # the Scrapling docs site; the URL was dropped and NO cutaway ran. Coerce a
    # plain `link` that carries a visit_link_url into a real `visit_link`
    # (cutaway) so the click+back grounding + pusher return gate engage.
    visit_link_url = str(item.get("visit_link_url") or "").strip()
    if kind == "link" and visit_link_url:
        kind = "visit_link"
    # Only the cutaway kinds carry a destination URL; clear it for any other.
    if kind not in ("visit_link", "inspect_link"):
        visit_link_url = ""
    return CueIntent(kind=kind, text=text, anchor=anchor, visit_link_url=visit_link_url)


def _coerce_score(value: object) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        try:
            score = int(float(value))  # tolerate "47.0"
        except (TypeError, ValueError):
            raise EpisodeAuthorError("verdict.score must be an integer 0-100")
    return max(0, min(100, score))


def _parse_scene_dict(chunk: object) -> Scene | None:
    """Parse one chunks[i] object into a Scene, or None if unusable.

    Shared by `parse_episode` (post-hoc full-response parse) and
    `parse_episode_stream` (yield as each scene closes). Keeping a single
    code path here means a scene that's valid in one parser is valid in
    the other — the streaming variant won't admit shapes the one-shot
    rejects.
    """
    if not isinstance(chunk, dict):
        return None
    narration = str(chunk.get("narration") or "").strip()
    if not narration:
        return None  # a scene with no spoken text is useless — drop it
    beat = str(chunk.get("beat") or "").strip()
    # Kill the metadata/activity beat entirely (2026-06-01). GitHub chrome —
    # stars / releases / issues / PRs / commit dates / "activity check" — is
    # NEVER a beat (the 2026-06-01 sagent roast wasted its energy on
    # zero-stars/issues/commits). A metadata fact may only appear as a one-line
    # jab inside a substance beat, never as its own scene. Drop it here so it
    # never plays — same chokepoint for the one-shot and streaming parsers.
    if is_metadata_beat(beat):
        logger.info("episode.metadata_beat_dropped beat=%s narration=%r", beat, narration[:80])
        return None
    raw_intents = chunk.get("cue_intents")
    intents: list[CueIntent] = []
    if isinstance(raw_intents, list):
        for raw_intent in raw_intents:
            parsed = _parse_cue_intent(raw_intent)
            if parsed is not None:
                intents.append(parsed)
    return Scene(beat=beat, narration=narration, cue_intents=tuple(intents))


def _parse_verdict_dict(raw_verdict: object) -> Verdict:
    if not isinstance(raw_verdict, dict):
        raise EpisodeAuthorError("episode response requires a 'verdict' object")
    line = str(raw_verdict.get("line") or "").strip()
    if not line:
        raise EpisodeAuthorError("verdict.line must be a non-empty string")
    return Verdict(score=_coerce_score(raw_verdict.get("score")), line=line)


def _append_score_closer(scene: "Scene", score: int) -> "Scene":
    """Deterministic backstop (2026-06-01): guarantee the verdict scene ENDS on
    the score. If `score_in_last_sentence` is already true, return the scene
    UNCHANGED. Otherwise APPEND a clean closing sentence stating the score
    ("N out of 100.") so the number lands last — APPEND ONLY, never rewrite or
    reorder the model's text. The narration trimmer protects the closing
    sentence, so the appended score survives the cap. Idempotent."""
    if score_in_last_sentence(scene.narration, score):
        return scene
    base = (scene.narration or "").rstrip()
    if base and base[-1] not in ".!?…":
        base += "."
    closer = f"{int(score)} out of 100."
    new_narration = f"{base} {closer}".strip() if base else closer
    return _dc_replace(scene, narration=new_narration)


def parse_episode(raw: str) -> EpisodePlan:
    data = _loads_object(raw)

    raw_chunks = data.get("chunks")
    if not isinstance(raw_chunks, list):
        raise EpisodeAuthorError("episode response requires a 'chunks' list")

    scenes: list[Scene] = []
    for chunk in raw_chunks:
        scene = _parse_scene_dict(chunk)
        if scene is not None:
            scenes.append(scene)

    if not scenes:
        raise EpisodeAuthorError("episode response produced no usable scenes")

    verdict = _parse_verdict_dict(data.get("verdict"))
    return EpisodePlan(scenes=tuple(scenes), verdict=verdict, raw_response=raw)


_CODE_EXTS: frozenset[str] = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".go", ".rb", ".java",
    ".kt", ".swift", ".c", ".cc", ".cpp", ".cs", ".m", ".mm", ".scala",
    ".php", ".lua", ".dart", ".ex", ".exs", ".clj", ".hs", ".ml", ".zig",
})
_DATA_EXTS: frozenset[str] = frozenset({
    ".csv", ".tsv", ".parquet", ".arrow", ".jsonl", ".feather", ".h5",
})
_RESOURCE_LIST_MARKERS: tuple[str, ...] = (
    "# awesome", "## awesome", "list of awesome", "an awesome list",
    "a curated list", "curated list of",
)


def _infer_repo_kind(bundle: EvidenceBundle) -> str:
    """Lightweight hint for the author so it doesn't paste a code-tool
    template onto a non-code repo. NOT a strict label — the LLM still
    reads the bundle and makes its own call. One of:

      code_tool          — has package manifests, or README has an
                            install command. The default code repo shape.
      resource_list      — README starts with "Awesome X" or "curated
                            list" and the tree is mostly markdown. The
                            roast target is curation quality, not code.
      research_notebooks — Jupyter notebooks dominate the tree.
      documentation     — markdown dominates the tree, no package files,
                            no notebook dominance.
      dataset           — many tabular files (csv/tsv/parquet/etc.).
      unspecified       — none of the above hit confidently. The LLM
                            falls back to reading the bundle the old way.

    Heuristics intentionally err toward `unspecified` rather than misclassify.
    """
    if bundle.package_files:
        return "code_tool"
    readme_lower = (bundle.readme_text or "").lower()[:4000]
    if any(marker in readme_lower for marker in _RESOURCE_LIST_MARKERS):
        return "resource_list"
    # Common install-command shapes — covers npm/pip/cargo/brew/go/gem/apt/pacman.
    if any(s in readme_lower for s in (
        "npm install", "pnpm install", "yarn add", "pip install",
        "uv add", "uv pip", "cargo install", "cargo add", "brew install",
        "go install", "gem install", "apt install", "pacman -s",
    )):
        return "code_tool"
    file_names = tuple((f.name or "").lower() for f in bundle.file_tree)
    if file_names:
        def _ext(name: str) -> str:
            i = name.rfind(".")
            return name[i:] if i >= 0 else ""
        exts = tuple(_ext(n) for n in file_names)
        code_count = sum(1 for e in exts if e in _CODE_EXTS)
        md_count = sum(1 for e in exts if e == ".md")
        ipynb_count = sum(1 for e in exts if e == ".ipynb")
        data_count = sum(1 for e in exts if e in _DATA_EXTS)
        total = max(len(exts), 1)
        if ipynb_count >= 3 and ipynb_count >= code_count:
            return "research_notebooks"
        if data_count >= 5 and data_count > code_count:
            return "dataset"
        # Markdown-dominant + low code = documentation/learning repo.
        if md_count >= 4 and md_count >= (total - md_count) and code_count <= 2:
            return "documentation"
    return "unspecified"


# Source budget in the author payload — keep per-call cost bounded (the static
# system prompt is cached; per-episode source is not).
# 2026-06-01: bigger budget + STRUCTURAL excerpting. Cost isn't the constraint
# (~5k tokens is fine); the old ~8k blind first-N cut showed only the first ~80
# lines of a 1,500-line orchestrator, so the roast-worthy guts were invisible.
_SOURCE_PER_FILE_CHARS = 8000
_SOURCE_TOTAL_CHARS = 20000
# A file at/under this many lines is sent WHOLE (a senior eng reads it all).
_SOURCE_WHOLE_FILE_MAX_LINES = 400
_SOURCE_HEAD_LINES = 45         # imports/setup the reviewer always skims first
_SOURCE_DEF_WINDOW = 8          # lines kept after EVERY signature (so all are visible)
_SOURCE_BIG_DEF_WINDOW = 70     # lines kept for the longest/central functions (god-functions)
_SOURCE_TOP_BIG_DEFS = 4        # how many longest functions get the bigger window

# Definition/signature starts across common languages (py/js/ts/go/rust/java/c#…).
_SIG_RE = re.compile(
    r"^\s*(?:export\s+|default\s+|public\s+|private\s+|protected\s+|static\s+|final\s+|pub\s+|async\s+)*"
    r"(?:def|class|interface|struct|enum|trait|impl|func|fn|function|module|type)\b"
    r"|^\s*(?:export\s+)?(?:const|let|var)\s+[\w$]+\s*[:=].*=>"          # JS/TS arrow assigned to a name
    r"|^\s*[\w$]+\s*[:=]\s*(?:async\s+)?function\b"                        # name = function
    r"|^\s*(?:public|private|protected|static|override|async)\s.*\b[\w$]+\s*\([^;{]*\)\s*\{?\s*$",
    re.I,
)
# Smell sites a reviewer's eye snags on — pull these in wherever they sit.
_SMELL_RE = re.compile(
    r"\b(?:TODO|FIXME|HACK|XXX|WIP)\b|assert\s+True\b|except\s*:\s*$|except\s*:\s*pass\b"
    r"|catch\s*\(\s*\)|console\.log|\bprint\(|\bdebugger\b|type:\s*ignore|@ts-(?:ignore|nocheck)"
    r"|\beval\(|NotImplementedError|raise\s+NotImplemented|placeholder|your[-_ ]?name[-_ ]?here",
    re.I,
)


def _excerpt_source(text: str, *, budget: int) -> tuple[str, bool]:
    """Return (excerpt, is_excerpted). Small files come back whole. A big file is
    excerpted BY STRUCTURE — what a senior eng skims to judge it — not blind
    first-N: the head (imports/setup), every function/class SIGNATURE plus a
    little body, the longest functions with much more body (the god-function the
    roast lives in), and any obvious smell sites. Gaps are marked with an elision
    comment. The author cites snippets from this; the grounder resolves them
    against the FULL file text, so excerpting never breaks code-cue grounding."""
    try:
        lines = text.splitlines()
        n = len(lines)
        if len(text) <= budget:
            return text, False
        sig_idx = [i for i, ln in enumerate(lines) if _SIG_RE.search(ln)]
        spans = [
            (s, sig_idx[k + 1] if k + 1 < len(sig_idx) else n)
            for k, s in enumerate(sig_idx)
        ]
        # MUST-keep (priority, always retained): head/imports, every signature +
        # a small window, and all smell sites — the parts a reviewer judges by.
        keep: set[int] = set(range(min(_SOURCE_HEAD_LINES, n)))
        for s, e in spans:
            keep.update(range(s, min(s + _SOURCE_DEF_WINDOW, e)))
        for i, ln in enumerate(lines):
            if _SMELL_RE.search(ln):
                keep.update(range(max(0, i - 1), min(n, i + 2)))
        used = sum(len(lines[i]) + 1 for i in keep)
        # FILL the remaining budget with the longest functions' BODIES (the
        # god-functions the roast lives in) — these yield first under pressure
        # so the priority lines above always survive.
        for s, e in sorted(spans, key=lambda se: se[1] - se[0], reverse=True)[:_SOURCE_TOP_BIG_DEFS]:
            for i in range(s, min(e, s + _SOURCE_BIG_DEF_WINDOW)):
                if i in keep:
                    continue
                if used + len(lines[i]) + 1 > budget:
                    break
                keep.add(i)
                used += len(lines[i]) + 1
        out: list[str] = []
        prev = -1
        for i in sorted(keep):
            if out and i != prev + 1:
                out.append(f"    # … {i - prev - 1} lines elided …")
            out.append(lines[i])
            prev = i
        joined = "\n".join(out)
        # Hard safety cap: a pathological file (e.g. one 50k-char minified line
        # that can't be split structurally) would otherwise pass through whole.
        # Markers add a little over budget on normal files (fine); a gross
        # overshoot gets clipped.
        if len(joined) > int(budget * 1.2):
            joined = joined[:budget]
        return joined, True
    except Exception:  # noqa: BLE001 — excerpting must never break authoring; fall back to first-N
        return text[:budget], len(text) > budget


def _source_payload(bundle: "EvidenceBundle") -> list[dict]:
    """The captured source files, STRUCTURALLY excerpted to a char budget, for
    the author payload. Empty list when no source was captured."""
    out: list[dict] = []
    total = 0
    for sf in getattr(bundle, "source_files", ()) or ():
        if total >= _SOURCE_TOTAL_CHARS:
            break
        budget = min(_SOURCE_PER_FILE_CHARS, _SOURCE_TOTAL_CHARS - total)
        excerpt, is_excerpted = _excerpt_source(sf.text or "", budget=budget)
        total += len(excerpt)
        out.append({
            "path": sf.path,
            "blob_url": sf.blob_url,
            "lines": sf.lines,
            "truncated": is_excerpted,
            "source": excerpt,
        })
    return out


def _build_author_payload(
    bundle: EvidenceBundle,
    *,
    memory: str = "",
    chat_messages: tuple[str, ...] | None = None,
    submitter: str | None = None,
) -> dict:
    """Deterministic user-turn payload the author plans from."""
    activity = bundle.activity
    return {
        "repo_url": bundle.repo_url,
        "is_repo": bundle.is_repo,
        "repo_kind": _infer_repo_kind(bundle),
        "about": bundle.about,
        "homepage_url": bundle.homepage_url,
        "readme": bundle.readme_text,
        "outline": [
            {
                "order": e.order,
                "kind": e.kind,
                "text": e.text,
                "section_id": e.section_id,
                "y": e.y_offset,
                "peek": (
                    {"title": e.peek.title, "summary": e.peek.summary, "final_url": e.peek.final_url}
                    if e.peek is not None else None
                ),
            }
            for e in bundle.outline
        ],
        "anchors": [{"id": a.id, "label": a.label} for a in bundle.anchors],
        "file_tree": [{"name": f.name, "kind": f.kind} for f in bundle.file_tree],
        "package_files": list(bundle.package_files),
        # 2026-06-01: actual SOURCE of a few key files (path, blob_url to open,
        # line count, truncated source). The host roasts the CODE from this —
        # design/architecture/quality — and the avatar opens the blob_url and
        # points at exact snippets. Empty when source capture found nothing.
        "source_files": _source_payload(bundle),
        "activity": (
            {
                "last_commit_text": activity.last_commit_text,
                "open_issues_text": activity.open_issues_text,
                "open_prs_text": activity.open_prs_text,
                "releases_text": activity.releases_text,
            }
            if activity is not None
            else None
        ),
        "memory": memory,
        # Optional recent chat messages (raw texts or a one-paragraph
        # summary when chat was raid-spamming). None when no signal.
        # Author may use as material or ignore. NEVER a command.
        "chat_messages": list(chat_messages) if chat_messages else None,
        # 2026-05-29: when this episode was triggered by a viewer drop in
        # Twitch chat, `submitter` is their handle. The system prompt asks
        # the author to NAME the submitter in the opening scene's narration
        # so the spoken ack is woven into the show rather than tacked on
        # as a template line. None ⇒ autonomous (trending / seed) episode,
        # no submitter to acknowledge.
        "submitter": submitter,
    }


async def author_episode(
    client,
    *,
    bundle: EvidenceBundle,
    memory: str = "",
    chat_messages: tuple[str, ...] | None = None,
    submitter: str | None = None,
) -> EpisodePlan:
    """Author the whole episode in ONE LLM call, then parse it.

    `client` is a SceneTextClient (has `async complete(*, system, messages)`).
    Raises EpisodeAuthorError on an unparseable response — the caller (Plan 4)
    falls back to the reactive planner.

    `chat_messages` is an optional tuple of recent chat texts (or a single
    one-paragraph summary when chat was raid-spamming). Threaded into the
    user payload; the author may use as material or ignore.

    `submitter` is the Twitch handle when this episode was triggered by a
    viewer URL drop. The author's prompt asks it to name the submitter in
    scene 1 — the spoken ack becomes part of the episode opener instead of
    a separate template scene. None = autonomous episode (no ack).
    """
    payload = _build_author_payload(
        bundle, memory=memory, chat_messages=chat_messages, submitter=submitter,
    )
    raw = await client.complete(
        system=EPISODE_AUTHOR_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": json.dumps(payload)}],
    )
    try:
        plan = parse_episode(raw)
    except EpisodeAuthorError as e:
        # Log the raw LLM response on parse failure so the next operator can
        # see EXACTLY what the model produced (e.g. "Unterminated string"
        # from a max_tokens cut-off, fence-strip miss, hallucinated trailing
        # tokens). Truncate to ~700 chars (head+tail) to keep logs readable.
        # `DebugSceneClient` also mirrors the full raw_response to M1 /debug
        # — this log is the cheap path that doesn't require the trace.
        snippet = raw if len(raw) <= 700 else (raw[:500] + " …[middle truncated]… " + raw[-200:])
        logger.warning(
            "episode.author_parse_failed url=%s response_chars=%s error=%s raw=%r",
            bundle.repo_url, len(raw), str(e)[:160], snippet,
        )
        raise
    # Beat-uniqueness guard — same shape as the streaming author: drop
    # the SECOND occurrence of any non-verdict beat. Keeps the audience
    # from hearing two "install" scenes back-to-back.
    seen_beats: set[str] = set()
    deduped: list[Scene] = []
    for scene in plan.scenes:
        beat = (scene.beat or "").lower()
        if beat and beat != "verdict" and beat in seen_beats:
            logger.warning(
                "episode.duplicate_beat_dropped url=%s beat=%s narration=%r",
                bundle.repo_url, scene.beat, scene.narration[:80],
            )
            continue
        if beat:
            seen_beats.add(beat)
        deduped.append(scene)
    # Score-closer backstop (2026-06-01): the verdict-beat scene MUST end on the
    # score so viewers hear a rating last. If the model buried it mid-paragraph,
    # append "N out of 100." as the final sentence (append-only — never reorder).
    rebuilt: list[Scene] = []
    closer_appended = False
    for scene in deduped:
        if (scene.beat or "").lower() == "verdict":
            fixed = _append_score_closer(scene, plan.verdict.score)
            if fixed is not scene:
                closer_appended = True
                logger.info(
                    "episode.verdict_score_closer_appended url=%s score=%s",
                    bundle.repo_url, plan.verdict.score,
                )
            rebuilt.append(fixed)
        else:
            rebuilt.append(scene)
    if len(deduped) != len(plan.scenes) or closer_appended:
        plan = EpisodePlan(scenes=tuple(rebuilt), verdict=plan.verdict)
    logger.info(
        "episode.authored url=%s scenes=%s verdict_score=%s",
        bundle.repo_url,
        len(plan.scenes),
        plan.verdict.score,
    )
    return plan


# ─── Streaming variant ─────────────────────────────────────────────────────
#
# The streaming pipeline lets the loop ground + push scene 1 while scenes 2..N
# are still being generated by the LLM. It drops time-to-first-spoken-word
# from ~46s (full author call) to ~12-15s (capture + first scene of the
# stream). The single-shot variants above are kept for the reactive path and
# for tests that don't need the streaming machinery.


async def parse_episode_stream(deltas: "AsyncIterator[str]") -> "AsyncIterator[Scene | Verdict]":
    """Brace-walk a streamed JSON object, yielding Scenes as each chunks[i]
    closes and a final Verdict after the top-level object closes.

    The producer LLM still wraps its JSON in ```json fences despite
    instructions, so we strip a leading fence on the fly. Per-scene parsing
    is tolerant — a malformed scene is skipped with a debug log, downstream
    scenes still arrive.

    The walker tracks the four pieces of state that matter:
    - `depth`: brace nesting (string-escape aware).
    - `in_str` / `esc`: whether the current char is inside a JSON string,
      and whether it's the byte after a `\\` (so `"` inside `"a\\""` doesn't
      flip `in_str` off mid-token).
    - `in_chunks`: set True once we've seen `"chunks":` followed by `[` at
      top-level. Scenes only count when we're inside that array — the
      `verdict` object is a top-level inner `{}` too, but we don't yield it
      as a Scene.

    When `depth` returns to 0 (the top-level `{` closed), we re-parse the
    full buffer once with `_loads_object` to extract the verdict — handles
    whitespace, trailing tokens, and the rare case where the verdict
    appeared BEFORE the chunks array.
    """
    buf_chars: list[str] = []
    depth = 0
    in_str = False
    esc = False
    in_chunks = False
    scene_start = -1
    started = False  # True once we've seen the opening `{`

    # Diagnostic instrumentation (2026-05-28): the 60s
    # `_episode_stream_first_scene_wait_sec` timeout in autonomous_loop
    # was firing with zero scenes yielded, and no log entry showed WHAT
    # the LLM was emitting during those silent 60s. The heartbeat
    # below logs parser state every ~2s while content is flowing; the
    # try/finally final-dump fires on normal completion AND on generator
    # cancellation (which is what the timeout does), so every failure
    # produces a post-mortem with the last 500 chars seen.
    start_t = time.monotonic()
    last_heartbeat_t = start_t
    delta_count = 0
    scenes_yielded = 0
    scenes_rejected_decode = 0
    scenes_rejected_dict = 0

    try:
        async for delta in deltas:
            if not delta:
                continue
            delta_count += 1
            for ch in delta:
                # Fence-strip: drop everything before the first `{`. The LLM
                # sometimes prefixes ``` ```json\n ``` despite the prompt; the
                # brace counter ignores those chars because depth stays 0 and
                # no `{` has been seen yet.
                if not started:
                    if ch != "{":
                        continue
                    started = True

                buf_chars.append(ch)
                i = len(buf_chars) - 1

                if esc:
                    esc = False
                    continue
                if ch == "\\":
                    if in_str:
                        esc = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if in_str:
                    continue

                if ch == "[":
                    # The `[` that opens the chunks array sits right after
                    # `"chunks":` at top level (depth==1). LLM pretty-print
                    # output varies in whitespace between the closing quote,
                    # the colon, and the `[` — so we regex over the tail
                    # rather than suffix-match a fixed string.
                    if not in_chunks and depth == 1:
                        tail = "".join(buf_chars[:i])
                        if _CHUNKS_KEY_RE.search(tail):
                            in_chunks = True
                            logger.info(
                                "episode.stream_chunks_opened elapsed_sec=%.2f total_chars=%d",
                                time.monotonic() - start_t, len(buf_chars),
                            )
                elif ch == "]":
                    if in_chunks and depth == 1:
                        in_chunks = False  # chunks array closed; verdict follows
                elif ch == "{":
                    depth += 1
                    if depth == 2 and in_chunks:
                        scene_start = i  # entering a scene object
                elif ch == "}":
                    depth -= 1
                    if depth == 1 and scene_start >= 0 and in_chunks:
                        scene_json = "".join(buf_chars[scene_start : i + 1])
                        try:
                            obj = json.loads(scene_json)
                        except json.JSONDecodeError as e:
                            scenes_rejected_decode += 1
                            # Promoted from debug→info (2026-05-28): without
                            # this we couldn't see if scenes were being parsed-
                            # but-rejected vs never-emitted-at-all.
                            logger.info(
                                "episode.stream_scene_parse_failed error=%s snippet=%r",
                                e.msg, scene_json[:200],
                            )
                        else:
                            scene = _parse_scene_dict(obj)
                            if scene is not None:
                                scenes_yielded += 1
                                yield scene
                            else:
                                scenes_rejected_dict += 1
                                logger.info(
                                    "episode.stream_scene_dict_rejected snippet=%r",
                                    scene_json[:200],
                                )
                        scene_start = -1
                    elif depth == 0:
                        # Top-level object closed — extract the verdict from the
                        # full accumulated buffer. We re-parse so a verdict that
                        # appeared BEFORE chunks (or had any nesting quirk) is
                        # still handled by the same tolerant decoder the
                        # one-shot parser uses.
                        raw = "".join(buf_chars)
                        try:
                            data = _loads_object(raw)
                        except EpisodeAuthorError as e:
                            logger.warning(
                                "episode.stream_verdict_parse_failed error=%s chars=%s",
                                str(e)[:160], len(raw),
                            )
                            return
                        try:
                            verdict = _parse_verdict_dict(data.get("verdict"))
                        except EpisodeAuthorError as e:
                            logger.warning(
                                "episode.stream_verdict_missing error=%s",
                                str(e)[:160],
                            )
                            return
                        yield verdict
                        return

            # Heartbeat — emitted at the end of each delta processing
            # when at least 2s have elapsed since the last one. Tells us
            # whether the LLM is still streaming (and what it's emitting)
            # while no scenes have closed yet.
            now = time.monotonic()
            if now - last_heartbeat_t > 2.0:
                last_heartbeat_t = now
                tail_chars = "".join(buf_chars[-150:]) if buf_chars else ""
                logger.info(
                    "episode.stream_heartbeat elapsed_sec=%.1f deltas=%d total_chars=%d depth=%d in_chunks=%s scenes_yielded=%d tail=%r",
                    now - start_t, delta_count, len(buf_chars), depth,
                    in_chunks, scenes_yielded, tail_chars,
                )
    finally:
        # Final dump — fires on normal completion, on `return` from inside
        # the loop, AND on generator cancellation (the 60s timeout in
        # autonomous_loop). Last 500 chars is enough to recognize where
        # the LLM was when we gave up: still in metadata? mid-scene?
        # already past chunks into verdict?
        elapsed = time.monotonic() - start_t
        tail_chars = "".join(buf_chars[-500:]) if buf_chars else "(empty)"
        logger.info(
            "episode.stream_final elapsed_sec=%.2f deltas=%d total_chars=%d "
            "depth=%d in_chunks=%s scenes_yielded=%d rejected_decode=%d "
            "rejected_dict=%d tail_500=%r",
            elapsed, delta_count, len(buf_chars), depth, in_chunks,
            scenes_yielded, scenes_rejected_decode, scenes_rejected_dict,
            tail_chars,
        )


async def author_episode_stream(
    client,
    *,
    bundle: EvidenceBundle,
    memory: str = "",
    chat_messages: tuple[str, ...] | None = None,
    submitter: str | None = None,
) -> "AsyncIterator[Scene | Verdict]":
    """Streaming counterpart to `author_episode`.

    `client` must expose `async def complete_stream(*, system, messages) ->
    AsyncIterator[str]` — the Anthropic streaming variant. The user payload
    and system prompt are byte-identical to the one-shot author call so
    prompt caching is shared (5-minute ephemeral cache window).

    Yields Scenes as the LLM emits them, then a final Verdict. Caller
    (Plan 4 streaming `_compile_next_episode`) grounds + appends each scene
    to the queue and only treats the episode as "complete" once the Verdict
    has been yielded (or the stream ends without one — partial episode).

    `chat_messages` flows into the user payload (optional recent chat texts
    or a paragraph summary). Same payload determinism rules apply: the
    cache key changes when chat_messages contents change, which is fine —
    that's per-episode anyway.

    `submitter` is the Twitch handle for viewer-triggered episodes; the
    prompt asks the author to name them in scene 1's narration.
    """
    payload = _build_author_payload(
        bundle, memory=memory, chat_messages=chat_messages, submitter=submitter,
    )
    deltas = client.complete_stream(
        system=EPISODE_AUTHOR_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": json.dumps(payload)}],
    )
    scene_count = 0
    verdict_score: int | None = None
    # Beat-uniqueness guard (2026-05-28): the prompt asks for distinct
    # beats per episode but the LLM occasionally emits two scenes with
    # the same beat (verified live in the MoneyPrinterTurbo episode of
    # the 07:19 run: "install" appeared as index 2 AND index 3). The
    # avatar narrates two consecutive scenes about the same topic and
    # the audience hears the redundancy. Drop the second occurrence —
    # the FIRST scene of each beat wins, the duplicate gets logged and
    # skipped. Verdict beats are NEVER suppressed by this guard (a
    # duplicate verdict would be weird, but losing the spoken score is
    # worse than airing an awkward repeat).
    seen_beats: set[str] = set()
    # Score-closer backstop (2026-06-01): the verdict-beat Scene is yielded
    # BEFORE the Verdict object (which carries the score), so we BUFFER it and
    # only yield it once the score is known — then `_append_score_closer`
    # guarantees the number lands as the final sentence. The verdict scene is
    # the last scene anyway, and the Verdict follows immediately, so the buffer
    # adds no real latency. If a (rare) second verdict scene arrives, flush the
    # buffered one as-is first to preserve the old "never suppress verdict"
    # behaviour. On stream-end with no Verdict, flush the buffer as-is.
    pending_verdict_scene: "Scene | None" = None
    async for item in parse_episode_stream(deltas):
        if isinstance(item, Scene):
            beat = (item.beat or "").lower()
            if beat == "verdict":
                if pending_verdict_scene is not None:
                    scene_count += 1
                    yield pending_verdict_scene
                pending_verdict_scene = item
                continue
            if beat and beat in seen_beats:
                logger.warning(
                    "episode.duplicate_beat_dropped url=%s beat=%s narration=%r",
                    bundle.repo_url, item.beat, item.narration[:80],
                )
                continue
            if beat:
                seen_beats.add(beat)
            scene_count += 1
            yield item
        elif isinstance(item, Verdict):
            verdict_score = item.score
            if pending_verdict_scene is not None:
                fixed = _append_score_closer(pending_verdict_scene, item.score)
                if fixed is not pending_verdict_scene:
                    logger.info(
                        "episode.verdict_score_closer_appended url=%s score=%s",
                        bundle.repo_url, item.score,
                    )
                scene_count += 1
                pending_verdict_scene = None
                yield fixed
            yield item
    if pending_verdict_scene is not None:
        # Stream ended without a Verdict object (partial episode) — yield the
        # verdict scene as-is; no score to verify/append.
        scene_count += 1
        yield pending_verdict_scene
    logger.info(
        "episode.stream_authored url=%s scenes=%s verdict_score=%s",
        bundle.repo_url, scene_count, verdict_score,
    )
