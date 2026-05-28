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
from collections.abc import AsyncIterator
from dataclasses import dataclass

from .episode_capture import EvidenceBundle
from .show_voice import SHOW_VOICE

logger = logging.getLogger(__name__)


CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section"})


_AUTHOR_HEADER = """\
You are the host of Repo Roast Court, a live software-critique show. Author the WHOLE roast arc for ONE GitHub repo, as an ordered list of scenes, from a STATIC evidence bundle (full README text, a document-ordered page outline, heading anchors, file tree, activity). You are NOT driving a live browser — you plan the entire episode up front from the bundle.

Arc (skip a beat only if the page gives nothing for it): about/pitch claim → what the project actually does (README body) → install/quickstart → examples/demo → verdict + one useful repair note.

Author narration in DOCUMENT ORDER: walk the page top-to-bottom (follow the outline's order). A camera glides down the README as you talk; it should not jump back up. Name things in the order they appear on the page.

Density (this is the show): every CONCRETE on-page thing your narration names — a quoted phrase, a heading, a file/folder, the install command, a badge, a link — gets a cue_intent. A dense beat names 4-6 receipts. Under-naming is the failure mode; over-point rather than under-point. ~90% of cue_intents should be kind "item" or "quote" (the cursor landing on a receipt); use "section" to move the camera to a heading and "link" for a visible link.

Each scene is ~16-24 seconds of speech (roughly 40-60 words). Produce at least 2 scenes. Keep direct quotes short — one per scene, under 12 words, and only text that actually appears in the README.
"""

_CALIBRATION_LADDER = """\
VERDICT — a hidden 0-100 score on a HARSH bouncer curve. Default posture: assume garbage until the receipts prove otherwise. A repo must EARN a number above ~60.
- 10-25: empty/boilerplate README, no real install, AI-buzzword salad, abandoned. (most "trending-but-empty")
- 30-45: the typical repo — pretty README, thin substance, buried install, marketing > receipts. (the bulk land here)
- 50-65: solid-but-flawed — it works, some docs/tests, one or two real gaps.
- 70-85: genuinely good — copy-pasteable install with expected output, real tests, honest claims, maintained. RARE.
- 90+: exceptional; almost never.
Target shape across many repos: median under ~40; 70+ in well under 20%; 85+ rare. The `line` is the spoken verdict (in voice). The `score` is the orderable number; it is normally hidden and only spoken on a dramatic reveal — but the spoken number, when used, MUST equal this score.
"""

_OUTPUT_FORMAT = """\
OUTPUT: return EXACTLY ONE JSON object, no markdown, no code fences, no commentary:
{
  "chunks": [
    {
      "beat": "claim|what_it_does|install|examples|demo|activity|verdict",
      "narration": "the spoken text for this scene",
      "cue_intents": [
        {"kind": "quote|item|link|section", "text": "<exact visible on-page text/label>", "anchor": "<phrase within THIS narration where the cursor should land>"}
      ]
    }
  ],
  "verdict": {"score": <int 0-100>, "line": "<spoken verdict in voice>"}
}
Rules for cue_intents: `text` must be text that actually appears in the bundle (a README quote, a heading label, a file name, a link label). `anchor` must be a substring of the SAME scene's narration; omit it only if the narration repeats `text` verbatim. Do not invent files, sections, or quotes that aren't in the bundle.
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
    section (a heading to move the camera to → scroll). `text` is the
    exact visible text/label. `anchor` is the narration phrase the cue
    fires on (a substring of the scene narration); empty falls back to
    `text`.
    """

    kind: str
    text: str
    anchor: str = ""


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
    return CueIntent(kind=kind, text=text, anchor=anchor)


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

    raw_verdict = data.get("verdict")
    if not isinstance(raw_verdict, dict):
        raise EpisodeAuthorError("episode response requires a 'verdict' object")
    line = str(raw_verdict.get("line") or "").strip()
    if not line:
        raise EpisodeAuthorError("verdict.line must be a non-empty string")
    verdict = Verdict(score=_coerce_score(raw_verdict.get("score")), line=line)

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
    logger.info(
        "episode.authored url=%s scenes=%s verdict_score=%s",
        bundle.repo_url,
        len(plan.scenes),
        plan.verdict.score,
    )
    return plan
