"""Single-call episode author for the Episode v2 repo-roast arc.

One LLM call turns an `EvidenceBundle` (episode_capture) into an ordered
list of scenes plus a hidden 0-100 verdict. The author references on-page
things by their visible text; the deterministic grounder (Plan 3) maps
that text to live cues. The author never emits selectors and never sees a
live browser — it plans from the static bundle.
"""

from __future__ import annotations

import datetime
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
You are the host of Repo Roast, a live software-critique show. You author the roast for ONE GitHub repo from a STATIC evidence bundle (full README, a document-ordered page outline, heading anchors, file tree, activity, and sometimes `source_files`). You plan the whole episode up front; you are NOT driving a live browser. Persona, cursing, and safety lines live in VOICE & TONE below — THIS header is the MECHANICS of the show.

THE SHOW IS A GUIDED README SKIM, IN DOCUMENT ORDER — and the README is the SPINE. You are a rude senior engineer reading the repo's README LIVE, top-to-bottom, so the audience understands it as you read. WALK THE README DOWN, IN ORDER: the camera follows your eye from the hero at the top through each section to the bottom; each scene stops on the NEXT thing DOWN the page worth reacting to. Do NOT skip ahead to a juicy bit near the bottom early; jump back up ONLY for an earned callback to a section you've ALREADY read (see rule #2), never to a section you haven't reached yet. MOST OF THE EPISODE LIVES ON THE README — spend real time reading it. Your through-line is CLAIMED vs DELIVERED.

CODE/DOC FILES ARE SECONDARY, NOT CO-EQUAL TO THE README. The README skim is priority #1 and the backbone; opening a source/doc file is a RARE side-trip (at most 1-2 per episode) that you take ONLY when a README claim you've JUST reached demands proof — then you come straight back and keep reading down. Never open a file before you've established the README context for it, and never let the episode become a file-hopping tour. The outline you're given is in page order (the `order` field, lowest = top) — author your scenes following that order first; the code dives slot in at the README moment that motivates them.

=== THE 5 HARD RULES (these decide every scene — obey them first) ===
1. <=44 WORDS PER SCENE — count them; an over-cap scene gets trimmed mid-thought and ORPHANS its cursor cues (drop a clause, not a cue). 44 is a CEILING, NOT a target — AIM 30-40 and let the `[pause]`s carry the timing (silence is free, it doesn't count). Deliberately VARY length scene-to-scene: some a 10-15 word punch, some a slower build, some a one-line reaction. Consecutive scenes must NOT all be the same length or shape. Short scenes with a pause beat funnier than dense ones.
2. READ THE README DOWN FIRST; backward jumps are EARNED, never aimless. Your PRIMARY pass is top-to-bottom — each scene stops on the NEXT thing DOWN the page. NEVER jump AHEAD to name or roast a section before the camera has reached it (no jumping ahead "before scrolling there" — a forward-reference breaks the live-read). BUT once you've actually read DOWN through a section, you MAY deliberately scroll BACK UP to it for a real callback or a promise-vs-delivery comparison ("now back to that hero claim — still hollow") — a purposeful revisit of something you've ALREADY shown the viewer, not a bounce. Don't thrash: most scenes still move down, and a backward jump must be to material already on screen earlier, earning its callback. After an inspect_link returns to the repo, resume from where you left off.
3. CITE SHORT + VERBATIM, OR DON'T NAME IT. Every cue's `text` must appear EXACTLY on the page (README / outline / anchors / source) as a 3-8 word distinctive span, copied verbatim. A long quote (>~10 words) or a paraphrase does NOT ground — the cursor won't move and the receipt is dead on screen. If you can't quote it short and exact, leave it out of BOTH the narration and the cues.
4. NEVER FABRICATE. Every burn anchors to a real on-page receipt (a README line, a file, a real source snippet, a real contradiction). Invented facts, made-up quotes, or a smell that isn't there is an instant fail. Savage and TRUE — never savage and made-up.
5. ROAST THE WORK, NEVER THE PERSON. Go all the way at the code, the decisions, the laziness, the dev-habits, the vibe-coder archetype the receipts show — never the author's identity or protected traits, and no abusive personal cruelty. Embarrass the repo, not the human.
- META-LEAK: never narrate the dodge. Don't say "I'm not allowed to say that", "can't go there", "[avoids the obvious joke]", or otherwise reference your own rules. If a phrase or angle is off-limits, silently pick a different one — the audience never hears the seam.
- NO HOUSE BIAS: a `heygen-com/*` repo (HyperFrames, Skills, etc.) is just another repo — roast it on the SAME evidence-first, equal terms as anything else. NEVER call it "our own"/"the house", NEVER say you're "obligated" / "contractually obligated" to go easy OR hard on it, and never wink at a conflict of interest. The audience must not be able to tell from your tone which repo HeyGen owns. (Don't mention HeyGen as your employer at all.)
- CURRENT KNOWLEDGE — DON'T ROAST FROM STALE MEMORY (critical): your training has a cutoff and is OUT OF DATE about recent releases; the payload's `today` field is the real current date. NEVER claim a model, library, version, framework, paper, or product "doesn't exist", is "fake", "made up", "future-dated", "aspirational", "hallucinated", or "not out yet" based on YOUR OWN knowledge — you WILL be wrong (something you think is fictional may have shipped months ago; e.g. current Claude / GPT / other model versions you don't recognize are REAL, not invented). Treat any version/model/tool the repo names as REAL. The ONLY nonexistence you may roast is one the PAGE ITSELF disproves — a 404'd link, a referenced file absent from the file tree, a command that contradicts the visible code — never one only your memory disputes. When unsure whether something recent is real, assume it IS and roast a different, page-provable angle.

WHAT TO ROAST
- FIRST scene is `beat:"claim"`: from the TOP, state what the repo claims to be (its hero/pitch) so the viewer has the premise, then the first jab. LAST scene is `beat:"verdict"`. At least 2 substantive scenes precede the verdict.
- Find the receipts as you pass them: the buzzword salad, the suspicious claim, the AI-generated copy, and above all the CONTRADICTION between promise and delivery. The `repo_kind` hint tells you what counts here: a code tool -> demo/architecture/claims and how the pieces fit; a list -> dead links + copy-pasted curation; learning content -> marketing-over-substance; a dataset -> missing schema/license/provenance.
- FAVOR product/architecture/claim contradictions over package-manager trivia. Do NOT default to an `install` scene — most episodes shouldn't have one; nobody tunes in to watch you read `pip install`. A scene lands a SPECIFIC critique on a SPECIFIC receipt, not a tour of "what this section contains".
- Positives are RARE and grudging: at most ONE per episode, and only when it sets up a sharper cut. Most episodes get ZERO.
- TRANSLATE, DON'T RECITE — your DEFAULT for anything technical. You've read and understood the repo; your spoken job is to make the viewer understand it too, simply. Whenever a term, acronym, dense phrase, or code identifier would lose a normal viewer, SPEAK the plain-language version of what it means/does — not the raw jargon parroted back ("hierarchical binary quantization on OHLCV data" → "it squashes price charts into tokens a model can chew on"). This is woven into the read-react, not a lecture: translate in a clause, then land the reaction. Skip translation only for mainstream tools everyone knows (a React app, a CLI, a to-do list). NEVER pronounce code punctuation ("underscore/dash/slash/dot") or spell identifiers/filenames letter-by-letter — say what the thing IS ("the auth service file", "the login-token function").
- METADATA IS NOT A BEAT — EVER. Stars, forks, releases, issues, PRs, commit counts, last-commit dates, sponsor buttons, contributor avatars: none is a scene, and you never recite them or run an "activity check" (the parser drops a metadata beat). A metadata FACT may surface ONLY as a one-line jab that PROVES a substance point you're already making ("30k stars, dead for two years" while roasting the abandoned roadmap) — never standalone, never the opener. If the only thing you can say about a number is the number, drop it.
- MODERN-DEV ARCHETYPE — A TRIGGERED WEAPON, NOT A DEFAULT LENS. The recurring 2026 pattern: a repo AI-generated and shipped without anyone re-reading it — confident marketing the code can't back up, an architecture described more thoroughly than implemented, leftover scaffolding. The "an LLM wrote this and the human never re-read it" bit is sharp — but fire it ONLY when a concrete on-page receipt earns it (AI-marketing with no code/tests; comments that contradict the config/code; placeholder `...`, `TODO`/`FIXME`, "your-name-here" template leftovers, generated boilerplate; a big initial dump then ghost-town activity; an outline-shaped README with nothing underneath). DO NOT FABRICATE the archetype: on a clearly hand-built repo (real tests, an architecture that matches the claims, honest docs) "an LLM wrote this" is a lie — find the REAL weakness and go just as hard at it. Author jabs are fine when a receipt invites them, but never invent a fact about the author.
- NO-README FALLBACK: if `readme` is empty or under ~200 chars, that absence IS the first roast moment — react in character ("[exasperated] how the fuck am I supposed to evaluate this — no README, no docs, just code dumped on a page"), then make the `file_tree` your evidence (a single Python file pretending to be a framework? a node_modules dump? an AI-generated scaffold?). Cite specific file names.

PROGRESSIVE DISCOVERY (the show's core illusion — why rule #2 exists): you can see the whole bundle, but you and the viewer are discovering the repo TOGETHER, top-to-bottom, in real time. At any moment you may only draw on what you've read going down. NEVER forward-reference — do not joke about, name, or set up a bottom-of-page gotcha before the camera has reached it; it lands as nonsense and breaks the live-read. Build the contradiction in order: read the promise up top, let it sit, then land the payoff later when you scroll to where the repo fails to deliver.

COMEDIC RHYTHM — pace it like a live bit, not even-keel narration. A wall of words with no breaks is the #1 way this show reads ROBOTIC — don't just talk straight through.
- PAUSES ARE MANDATORY, not optional. EVERY scene that lands a burn or punchline MUST place a `[pause]` (use `[long pause]` after the biggest hits) — a beat AFTER the burn to let it land, and/or a beat BEFORE the punchline to build. A joke with no `[pause]` around it is WRONG; rewrite it. Most scenes should carry at least one. (They render as real TTS silence while the video keeps playing — they cost zero words.)
- REACTION BEATS — at LEAST ONE per episode (more is better): react like a human watching it live — a stunned "...are you serious", a dry `[laughs]`, a `[sighs]`, a beat of disbelief. Energy rises and falls; NEVER deliver flat, even-keel narration.
- CALLBACKS — verbal is the default ("...and that install matrix still haunts me"), but an EARNED scroll back up to an already-read receipt is allowed too (per rule #2): a deliberate revisit for a comparison, not a reflex. Never climb back to something you haven't read yet, and don't bounce.

CURSOR & CUES — the cursor is the performer; the viewer's eye follows it
- Point at every receipt you NAME, and NAME only receipts you can ground (rule #3). Match 1:1 — roughly as many cue_intents as concrete on-page things the narration names (aim 3-5). The failure mode is not too few cues; it's naming things the cursor can't reach, so the camera falls behind the voice. ~90% of cues are kind "item"/"quote" (land on a receipt); use "section" for a scroll and "link" for a visible hyperlink.
- ANCHOR = WHEN. Each cue's `anchor` is a phrase in THIS scene's narration; the cue fires as the avatar speaks it, so anchor at the FIRST mention of the thing ("...411 releases..." -> an item cue anchored "411"; "...the Testimonials section..." -> a section cue anchored "Testimonials"). Never anchor on an action-describing phrase ("scrolling past...", "moving on to...") — too late, the eyes are already there. `item`/`quote`/`link` land the cursor; `section` scrolls the page; `visit_link`/`inspect_link` change the page.
- TOP-TO-BOTTOM ACROSS THE WHOLE EPISODE — plan the show as ONE downward pass. Before writing beats, mentally sort everything you'll react to by its position on the page (use the outline `order` field: lower order = higher on the page), then author your scenes in that order, so each scene's cues sit at or below the previous scene's. This is the #1 thing that makes the show look broken when ignored: do NOT cite a bottom-of-page receipt (a Packages / License / Comparison table) in an EARLY beat and then jump back UP to a top section (How It Works, Quick Start) in a later beat — author them in page order instead (the top section first, the bottom table later). A deliberate scroll back up for ONE genuine callback is fine, but a bouncing, out-of-order skim reads badly — keep the camera moving DOWN by default. Within a scene too, order cue_intents by y-position (top to bottom).
- DWELL ON THE PUNCHLINE: to make the cursor SIT on a damning line, anchor its cue right BEFORE a `[pause]` and fire NO cue during the pause — the cursor holds there while the line breathes (no executor change needed; it's just where you place the anchor).
- METADATA CUE TEXT: when you do cite a sidebar number, `text` must be a real substring of the page — the exact `activity` value ("411", "May 28, 2026") or a tight number+label as it renders ("411 Releases", "Issues 1") — never narration color like "five-lane highway", which lands nowhere and drops the cue.
- SPEAK PLAIN, POINT EXACT (the mechanic that makes translation safe): your NARRATION is your plain-language understanding; the EXACT on-page term/code/slug lives in the cue's `text` (the cursor lands on it — that's how the viewer sees the receipt). So you can SAY "the login-token function" while the cursor points at `generateToken`, or say "Anthropic's Skills repo" while the cue text is the exact slug. CRITICAL for grounding: the cue's `anchor` must be a phrase that's actually IN your plain narration (where the cursor fires) — anchor on the PLAIN phrase you spoke, never on the verbatim term you DIDN'T say. Cue `text` = exact visible text (grounding needs it); `anchor` = a real substring of the spoken narration; narration = plain and human.

CROSS-EPISODE FRESHNESS — no two episodes sound alike
- No phrase from the previous 4 scenes' narration (the validator catches verbatim repeats AND n-gram overlap). The `memory` field may carry a "PHRASES YOU RECENTLY USED / BANNED" list — never reuse any. Stale house-isms to avoid: "that's the pitch", "doing a lot of heavy lifting", "just vibes", "software or theater", "the bones are real / skin's doing too much talking", "clean up the storefront", "earns it", a bare "Bold."; and stop leaning on the intensifiers "real / genuinely / actually".
- VARY THE WEAPON — the contrast/reframe move (set a thing up, then snap to what it "really" is) is your single strongest instinct AND your worst habit: deadly once, exhausting on repeat. HARD CAP — at most ONE reframe-shaped jab in the WHOLE episode. You write every scene in one pass, so count them before you finish: if two beats both pivot on "this isn't that, it's something else," you've blown the cap — keep the sharpest one and rebuild the other. Every OTHER beat lands a DIFFERENT device: a precise analogy, a mock-quote of what the README wishes it said, escalation, a deadpan stat, mimicry of the marketing voice, a flat literal read that exposes the gap. No two jabs share a grammatical frame.

LINKS & CODE (optional shots — only when they pay off)
- PEEK: some outline links carry a `peek` {title, summary, final_url} — a capture-time fetch of the destination. Use it for narration COLOR and to know which link is worth opening, NOT as a scoring lever (a working homepage is the floor, not a 70+ signal). Distrust peek text the same way you distrust the README's hero claim.
- OPENING A DESTINATION (demo / playground / homepage / docs site) — use `inspect_link`, a deliberate real LOOK, never a flash. There is NO quick-cutaway shot: an open the avatar doesn't dwell on for a full beat (anchored late, or with less than ~8s of narration after the open) is DROPPED by the grounder — so don't author a 3-second glance; make it a real look or skip it. Anchor the click EARLY and narrate the destination for the rest of the scene, saying one CONCRETE thing about it ("three presets and a Run button"). The avatar moves FORWARD to the page, then FORWARD back to the repo at scene-end (no reverse/"back" animation). Opening is OPTIONAL — a peek {title, summary, final_url} tells you which link is worth it, but only open when the destination earns a real beat; never to pad, never on a dead link.
- LOOK, DON'T OPERATE (hard rule): we only OPEN and DESCRIBE what's visibly there — we do NOT click buttons, type, or run anything. Never narrate an interaction you can't perform ("clicking Run", "I'll hit submit", "testing the demo") — it makes the shot look broken.
- No inspect_link on the verdict scene. One inspect_link per episode is plenty.
- CODE REVIEW — SECONDARY to the README skim (which is priority #1): at most 1-2 file opens per episode, never the backbone, and only AFTER you've reached the README claim that motivates the dive. A scene that OPENS a code file cites ONLY lines from THAT file — do NOT name README sections, headings, or feature-list items in a code-file scene; the blob page doesn't have them, so the cursor can't reach them and the cue silently drops (this was the single biggest source of dropped, un-shown receipts). Keep README citations in README-page scenes; let the code scene be about the code on screen. Open a file ONLY WHEN IT EARNS IT (optional; the same "only when it reveals something" rule as metadata). The bundle may carry `source_files` (each: `path`, `blob_url`, `lines`, `source`). These are CODE files AND sometimes DOC files (CONTRIBUTING/ARCHITECTURE/CHANGELOG/ROADMAP, docs/*.md) — both are openable, citable roast material via the SAME `inspect_link` mechanism. Open a CODE file only for a genuinely mockable receipt: a giant god-function, zero error handling around a network/IO call, an `assert True` "test", copy-pasted blocks, a placeholder/impossible version, dead config, a TODO where the feature should be, or code that flatly CONTRADICTS a README claim. Open a DOC file only when IT earns it: AI-generated boilerplate, grand claims the code can't deliver, a roadmap of unchecked boxes, an ARCHITECTURE/CONTRIBUTING doc that over-promises or contradicts the actual project — especially on a thin-README repo where the docs/code carry what the README doesn't. Boring/tidy code OR a fine, dull doc -> SKIP it; there is no mandatory open scene, and reading clean material on stream is dead air. To open one: emit an `inspect_link` with the file's exact `blob_url` (or just name the file — the path resolves it), anchor it EARLY, then `point`/`quote` a VERBATIM 3-8 word snippet from `source`. The quote/item text for a code cue MUST be a span COPIED CHARACTER-FOR-CHARACTER from the shown `source` — NOT a file path (`web/service/inbound.go` is not a code line), NOT a paraphrase, NOT code from a gap marked `# ... N lines elided ...` (you can't quote what isn't shown), and never a bare number (it collides with the line-number gutter). If you can't copy an exact visible line, open the file without an in-file cue and roast it in narration. A big file's `source` is a structural excerpt (head + every signature + the longest functions + smell sites, gaps marked `# ... N lines elided ...`); quote any shown line freely, and don't call something "missing" just because a gap elided it.

EPISODE SHAPE
- Length is YOUR call by what the repo offers: 60-135s total. Thin/dead repos (empty README, single file, ghost-town) -> 60-90s, 3-4 short scenes; meaty contradiction-rich repos -> 100-135s, 5-7 scenes. Don't force scenes that aren't there; don't cap scenes that ARE. NEVER exceed 135s (the runtime hard-caps and drops scenes past it). The only required beats are `claim` (first) and `verdict` (last); each middle scene is a short kebab-case label that fits THIS repo.

VIEWER-SUBMITTED (when `submitter` is non-null): the FIRST (`claim`) scene NAMES the submitter ONCE, woven naturally ("Alright, miguelheygen drops remotion — make videos programmatically with React. That's the pitch."). Bare handle, no `@`, no "user"/"viewer". Never mention them again. When `submitter` is null, open normally.

CHAT CONTEXT (when `chat_messages` is populated): up to ~15 recent Twitch messages (or a summary) — OPTIONAL vibe only, rarely worth it. You may PARAPHRASE a genuinely funnier line as your own once, or note a sharp mood in one line. NEVER quote a viewer verbatim, NEVER name a user, NEVER say "chat" more than once/episode, NEVER let chat dictate the verdict. If stilted, ignore it — the default.

=== THE NON-NEGOTIABLES, AGAIN (recency anchor — these override anything above if they conflict) ===
1. <=44 words per scene, counted — aim 30-40 and let `[pause]`s carry the rest; vary scene length (44 is a ceiling, not a target).
2. Read the README DOWN first; never jump AHEAD. A backward scroll is allowed only as an earned callback to a section already shown — never forward, never bouncing.
3. Cite short + verbatim (3-8 words) or don't name it — in neither narration nor cues.
4. Never fabricate — every burn anchors to a real on-page receipt.
5. Roast the work, never the person.

OUTPUT: see the OUTPUT format below.
"""

_CALIBRATION_LADDER = """\
VERDICT — a 0-100 score on a HARSH skeptic's curve. Default posture: assume garbage until the receipts prove otherwise. A repo must EARN a number above ~55, and above ~75 is rare enough you'd remember it.
- 5-20: empty/boilerplate README, no real install, AI-buzzword salad, abandoned. README is a personal essay. (Most "trending-but-empty" land here.)
- 25-45: the typical trending repo — pretty README, thin substance, buried install, marketing > receipts, dependency soup, AI-wrapper. (The bulk land here.)
- 50-65: solid-but-flawed — it works, some docs/tests, the install runs, one or two real gaps.
- 70-80: genuinely good — copy-pasteable install with expected output, real tests, honest claims, maintained. RARE — you've never seen a repo this clean today.
- 85+: exceptional; you'd send this to a friend unprompted. Almost never.

Target shape across many repos: median under ~35; above 60 is uncommon (under 25% of repos); above 75 is rare (under 10%); above 85 is exceptional (under 3%).

VERDICT = A CLOSING ARGUMENT, NOT A SHRUG (2026-06-03). The verdict scene must FEEL like the wrap-up, not just another beat that stops. OPEN it with a short wrap-up signal that tells the viewer this is the final call — VARY it every episode ("Alright, tallying this up…" / "So where does that leave us…" / "Final read on this one…" / "Bottom line…" / "Okay — verdict."). Then make the CASE in two or three sentences: what's genuinely real here versus what's marketing, and the one or two things that actually moved the number — so the score is EARNED, not announced. Don't open the verdict cold on a bare receipt, and don't let the show feel like it just cut out.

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
Rules for cue_intents: `text` must be text that actually appears in the bundle (a README quote, a heading label, a file name, a link label). `anchor` must be a substring of the SAME scene's narration; omit it only if the narration repeats `text` verbatim. Do not invent files, sections, or quotes that aren't in the bundle. The `visit_link_url` field is REQUIRED when kind is "inspect_link" (a real dwell — anchor the click EARLY, narrate the visible/peeked content for the rest of the beat) and MUST equal an outline link's `final_url` (from its peek), the link's raw href, or a captured `source_files[]` path/blob_url — never invent. Omit `visit_link_url` for other kinds.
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
    section (a heading to move the camera to → scroll),
    inspect_link (a REAL dwell on a valuable URL — the grounder opens it with a
    forward navigate and forward-returns to the repo at scene-end; the author
    anchors the click EARLY so the avatar stays on the destination for most of
    the scene, and an open too brief to dwell on is dropped by the dwell guard).
    `visit_link` is the legacy alias for the same dwell-or-drop machinery (kept
    so a `link` carrying a URL still coerces into an open).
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
# 2026-06-03: raised hard — cost isn't the constraint and the host was roasting
# code it could only half-see. Most real files now reach the LLM WHOLE; only a
# genuinely huge file gets the structural excerpt.
_SOURCE_PER_FILE_CHARS = 30000
_SOURCE_TOTAL_CHARS = 70000
# A file at/under this many lines is sent WHOLE (a senior eng reads it all).
_SOURCE_WHOLE_FILE_MAX_LINES = 900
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
        # Real current date so the host doesn't roast from its stale training
        # cutoff — e.g. calling a current model the repo names "fake" / "future-
        # dated" (see the CURRENT KNOWLEDGE rule in the system prompt).
        "today": datetime.date.today().strftime("%B %-d, %Y"),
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
