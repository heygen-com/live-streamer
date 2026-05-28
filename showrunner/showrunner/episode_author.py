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
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .episode_capture import EvidenceBundle
from .show_voice import SHOW_VOICE

# `"chunks"` key at top-level, with arbitrary whitespace around the `:`.
# Matches LLM pretty-print output like `"chunks":  [` and `"chunks"  :  [`.
# Anchored at end-of-tail because the brace walker checks the buffer right
# before the `[` it just consumed.
_CHUNKS_KEY_RE = re.compile(r'"chunks"\s*:\s*$')

logger = logging.getLogger(__name__)


CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section", "visit_link"})


_AUTHOR_HEADER = """\
You are the host of Repo Roast Court, a live software-critique show. Author the roast for ONE GitHub repo from a STATIC evidence bundle (full README text, a document-ordered page outline, heading anchors, file tree, activity). You are NOT driving a live browser — you plan the entire episode up front from the bundle.

THE SHOW IS SELECTIVE, NOT COMPREHENSIVE (this is the most important rule — read it twice)
- You are NOT a presenter doing a section-by-section unpacking. You are a bouncer picking which sections are worth stopping on to roast.
- Read the WHOLE bundle first. Identify the 2-4 ROAST-WORTHY moments — the buzzword salad, the suspicious claim, the missing install step, the dependency soup, the AI-generated copy, the demo-theater, the contradiction between claim and evidence. Those are your scenes.
- Skip everything else. You do NOT need to cover the README top-to-bottom. You do NOT need to describe every heading. You do NOT need to summarize what the tool does in a friendly way. If a section is unremarkable, IGNORE IT and move on.
- A scene should land a SPECIFIC critique on a SPECIFIC receipt — not a tour of "what this section contains."
- Default mode is DISMISSIVE. The repo is guilty until proven otherwise. Most observations are negative.
- Maximum 1-2 positive comments for the WHOLE repo. A ceiling, not a target. Most repos get zero positives.
- Target episode length: 3-5 scenes total INCLUDING the verdict (NOT 6, not 7). Quality over coverage. Operator hard constraint 2026-05-28: episodes must run 50s-120s of audio. With each scene at 18-22s, 3 scenes = ~60s, 5 scenes = ~110s. SIX SCENES OR MORE = TOO LONG, the runtime will truncate the tail. Pick your strongest 2-4 critique beats + a tight verdict.

ORDER: walk the outline top-to-bottom (camera glides DOWN, never bounces back up to a section already covered). But SKIP sections that don't deserve a beat. You don't have to stop at every heading.

GATING NOTICE — the director rejects scenes that violate these. Stay inside the lines on EVERY scene:
1. Length: each scene MUST be ≤26 seconds of speech (~60 spoken words). Going over rejects the scene. Aim ~50 words to leave headroom.
2. Length minimum: each scene MUST be ≥16 seconds of speech (~42 spoken words). Going under rejects the scene.
3. Phrase reuse: NO phrase that already appeared in the previous 4 scenes' narration. The anti-repeat validator catches both verbatim repeats AND n-gram overlap. If you find yourself reusing imagery (e.g., "blazer", "hostage", "witness protection"), STOP and pick a fresh metaphor.
4. Cue anchors: every `anchor` in a `cue_intent` MUST be a substring of THAT scene's narration. If the anchor isn't in the narration text, the cue is dropped.
5. Cue text: every `text` in a `cue_intent` MUST appear verbatim in the README, outline, or anchors. Inventing a receipt that isn't on the page is a hard reject.
6. Verdict scene: only emit a scene with beat="verdict" when you have given evidence on at least 3 of these 6 categories across earlier scenes: claim_clarity, install_quality, examples, demo_reality, maintenance, viability. Premature verdict scenes get rejected.

CUE DENSITY — every CONCRETE on-page thing the narration names gets its own cue_intent
- If a sentence names 3 receipts (e.g., "the install command, the Quickstart section, and the Rules table"), emit 3 cue_intents IN THAT ORDER (matching where they appear in the spoken sentence).
- Aim for 4-6 cue_intents per scene. Under-pointing is a failure mode; over-point rather than under-point.
- ~90% of cue_intents should be kind "item" or "quote" (cursor lands on a specific receipt). Use "section" sparingly for camera moves and "link" for visible hyperlinks.

METADATA (stars, commits, issues, PRs, releases, sponsor buttons, contributor avatars, last commit timestamp) is FAIR GAME for the roast — it's evidence like anything else. Point at it when the receipts justify a critique ("411 releases and one open issue — either the tracker is immaculate or the maintainer is closing things with terrifying speed"). But METADATA IS SECONDARY: spend roughly 70% of beats on README/product substance (pitch, install, examples, claims, demo), 30% on metadata/chrome/activity. Never OPEN the episode with a star-count joke — start with a product receipt.

METADATA CUE TEXT — when narrating activity/sidebar (releases, PRs, issues, last commit), the cue_intents[i].text MUST be a substring of the visible page: prefer the exact `activity` payload values (e.g. activity.releases_text = "411", activity.open_prs_text = "321", activity.open_issues_text = "1", activity.last_commit_text = "May 28, 2026"), OR a tight phrase that combines a number with its label exactly as it appears on the GitHub sidebar (e.g. "411 Releases", "Issues 1", "1 Open"). Do NOT invent a phrase like "five-lane highway" as cue_intent text — that's narration color, not a page receipt. The grounder resolves these text= cues against the full-page innerText (including the right sidebar), so accurate citation of sidebar text WILL land the cursor on the sidebar; loose paraphrases land it nowhere (cue dropped).

DOCUMENT ORDER (within a scene): cue_intents must reference outline items in non-decreasing y-position. The grounder drops cues that jump >800px backward.

PEEK DATA — context only, NOT a scoring lever (§7+§8)
- Some outline entries with kind="link" carry a `peek` object: `{"title", "summary", "final_url"}`. That's a quick server-side fetch of the destination — title + first ~400 chars of body — done at capture time so you can author with awareness of what the link leads to.
- USE peek for narration COLOR ("the homepage is a single gradient and a CTA — that's where the receipts allegedly live"), NOT for upgrading the score. A working homepage is the bare minimum, not a 70+ signal. A polished docs site does not make a thin README into a real product.
- Peek summaries can be marketing copy; the README is still the primary evidence. Distrust peek text the same way you distrust the README's hero claim — both can be written by the same hand.
- Peek is OPTIONAL — author scenes can ignore it entirely. Most scenes should.

VISIT_LINK — the curiosity-click cue (§7+§8) — USE IT MORE, NOT LESS
- A cue_intent kind, "visit_link", takes the avatar briefly to the URL and brings it back. Target 1-2 visit_link cues per episode (operator preference 2026-05-28). The audience watches the avatar physically OPEN the demo / playground / homepage — that's a structurally different shot from "narrating about the README", and it makes a real-world product feel real-world. Use it whenever a peek shows ANY of these and the link is in the outline:
  - A live playground or sandbox (the audience clicks "try it" with us)
  - A demo page (we go SEE the product, not just read about it)
  - A real homepage (especially when the marketing site contradicts the README — receipts!)
  - A docs / examples / tutorial / getting-started page (the audience SEES whether the docs are honest)
  - A blog post or showcase the README cites as proof
- DO NOT use visit_link on the verdict scene (the score moment must be on-page, not on a detour).
- Shape: `{"kind": "visit_link", "text": "<visible link label from outline>", "anchor": "<phrase in THIS narration where the click fires>", "visit_link_url": "<the URL>"}`. The grounder requires `text` to match an outline entry with kind="link" — otherwise the cue is silently dropped. Peeks already pre-fetched these links for you; use the peek summary to know which one is worth visiting.
- The grounder pairs the click with a `back` cue anchored to the end of the SAME scene's narration. So phrase the scene as: open with a setup (~1 sentence), include the visit_link cue mid-narration (~3 seconds on destination), and end on a line that lands the avatar back on the repo before the next scene begins. Don't author a separate "back on the repo" scene — that's automatic.
- Two visit_links in one episode is OK if they're DIFFERENT shots (demo + docs, not demo + demo). Two visits to the same URL is wasteful.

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

SPEAK THE NUMBER (operator preference 2026-05-28): the verdict scene's `line` MUST audibly state the score — say it as "[N] out of 100" or "I'm giving this a [N]" or similar, so the audience HEARS the rating. Don't bury it. The spoken number MUST equal the `score` field exactly.
"""

_OUTPUT_FORMAT = """\
OUTPUT: return EXACTLY ONE JSON object, no markdown, no code fences, no commentary:
{
  "chunks": [
    {
      "beat": "claim|what_it_does|install|examples|demo|activity|verdict",
      "narration": "the spoken text for this scene",
      "cue_intents": [
        {"kind": "quote|item|link|section|visit_link", "text": "<exact visible on-page text/label>", "anchor": "<phrase within THIS narration where the cursor should land>", "visit_link_url": "<URL — visit_link only>"}
      ]
    }
  ],
  "verdict": {"score": <int 0-100>, "line": "<spoken verdict in voice>"}
}
Rules for cue_intents: `text` must be text that actually appears in the bundle (a README quote, a heading label, a file name, a link label). `anchor` must be a substring of the SAME scene's narration; omit it only if the narration repeats `text` verbatim. Do not invent files, sections, or quotes that aren't in the bundle. The `visit_link_url` field is REQUIRED when kind="visit_link" and MUST equal an outline link's `final_url` (from its peek) or the link's raw href — never invent. Omit `visit_link_url` for other kinds.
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
    avatar takes a brief detour to this URL — grounder emits click+back).
    `text` is the exact visible text/label. `anchor` is the narration
    phrase the cue fires on (a substring of the scene narration); empty
    falls back to `text`. `visit_link_url` is populated only when
    `kind == "visit_link"` and carries the target URL of the detour.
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


def _parse_cue_intent(item: object) -> CueIntent | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or "").strip().lower()
    text = str(item.get("text") or "").strip()
    if kind not in CUE_INTENT_KINDS or not text:
        return None
    anchor = str(item.get("anchor") or "").strip()
    visit_link_url = str(item.get("visit_link_url") or "").strip() if kind == "visit_link" else ""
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


def _build_author_payload(bundle: EvidenceBundle, *, memory: str = "") -> dict:
    """Deterministic user-turn payload the author plans from."""
    activity = bundle.activity
    return {
        "repo_url": bundle.repo_url,
        "is_repo": bundle.is_repo,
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
    }


async def author_episode(client, *, bundle: EvidenceBundle, memory: str = "") -> EpisodePlan:
    """Author the whole episode in ONE LLM call, then parse it.

    `client` is a SceneTextClient (has `async complete(*, system, messages)`).
    Raises EpisodeAuthorError on an unparseable response — the caller (Plan 4)
    falls back to the reactive planner.
    """
    payload = _build_author_payload(bundle, memory=memory)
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
    if len(deduped) != len(plan.scenes):
        plan = EpisodePlan(scenes=tuple(deduped), verdict=plan.verdict)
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

    async for delta in deltas:
        if not delta:
            continue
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
                        logger.debug(
                            "episode.stream_scene_parse_failed error=%s snippet=%r",
                            e.msg, scene_json[:200],
                        )
                    else:
                        scene = _parse_scene_dict(obj)
                        if scene is not None:
                            yield scene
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


async def author_episode_stream(
    client,
    *,
    bundle: EvidenceBundle,
    memory: str = "",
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
    """
    payload = _build_author_payload(bundle, memory=memory)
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
    async for item in parse_episode_stream(deltas):
        if isinstance(item, Scene):
            beat = (item.beat or "").lower()
            if beat and beat != "verdict" and beat in seen_beats:
                logger.warning(
                    "episode.duplicate_beat_dropped url=%s beat=%s narration=%r",
                    bundle.repo_url, item.beat, item.narration[:80],
                )
                continue
            if beat:
                seen_beats.add(beat)
            scene_count += 1
        elif isinstance(item, Verdict):
            verdict_score = item.score
        yield item
    logger.info(
        "episode.stream_authored url=%s scenes=%s verdict_score=%s",
        bundle.repo_url, scene_count, verdict_score,
    )
