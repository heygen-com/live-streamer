# Episode v2 — Plan 2: Episode Author Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty.

**Goal:** In ONE LLM call, turn an `EvidenceBundle` (Plan 1) into a complete repo-roast episode: an ordered list of scenes (each `{beat, narration, cue_intents[]}`) plus a hidden `verdict {score 0-100, line}` — parsed tolerantly into typed dataclasses the grounder (Plan 3) will consume.

**Architecture:** A new `episode_author.py` holds the typed plan (`CueIntent`/`Scene`/`Verdict`/`EpisodePlan`), a tolerant parser (`parse_episode`, fence-strip + `raw_decode` ported from the reactive `_loads_object`), a deterministic user-payload builder (`_build_author_payload`), and `author_episode(client, *, bundle, memory)` which calls the existing `SceneTextClient` and parses the result. The system prompt is purpose-built for the storyboard model — a shared `SHOW_VOICE` block (new `show_voice.py`) + an author header + the bouncer calibration ladder + the output-format spec. **It deliberately does NOT reuse the reactive `STABLE_SYSTEM_PROMPT` mechanics** (authored_shots / element:N / "plan exactly ONE next scene") — those are a different output model and confused the v1 author.

**Tech Stack:** Python 3.12, `pytest` + `pytest-asyncio`. Tests run from `showrunner/` with `uv run pytest -q`.

**Depends on:** Plan 1 (`episode_capture.EvidenceBundle`). Episode mode stays OFF — nothing in the live loop calls `author_episode` yet (that's Plan 4). The reactive path and `STABLE_SYSTEM_PROMPT` are **not modified** in this plan.

**Type contract for Plan 3 (must stay stable):** `CueIntent(kind, text, anchor)`, `Scene(beat, narration, cue_intents)`, `Verdict(score, line)`, `EpisodePlan(scenes, verdict, raw_response)`. `kind ∈ {"quote","item","link","section"}`. The author references on-page things **by their visible text/label**; the grounder (Plan 3) deterministically maps text → live selector against the bundle. The author never emits selectors.

**Baseline note:** 3 director tests fail on the current tree (kept, unrelated to this plan — fixed in Plan 3). This plan must not increase the failure count.

---

## File Structure

- **Create** `showrunner/showrunner/episode_author.py` — dataclasses, parser, payload builder, `author_episode`, and `EPISODE_AUTHOR_SYSTEM_PROMPT`. One responsibility: the single-call author.
- **Create** `showrunner/showrunner/show_voice.py` — `SHOW_VOICE` constant: the single source of truth for persona/tone/banned-isms/safety/examples, shared by the author (and, in a later plan, the reactive prompt). One responsibility: voice spec.
- **Create** `showrunner/tests/test_episode_author.py` — parser, payload, wiring, and prompt source-pin tests.

> **Deferred (NOT this plan):** unifying `SHOW_VOICE` into the reactive `STABLE_SYSTEM_PROMPT` (the spec's section H ideal). Doing it now would touch the live reactive prompt and risk behavior drift. Plan 2 introduces `SHOW_VOICE` as the new single source and uses it for the author only; a later, golden-hash-guarded refactor can point the reactive prompt at it. This is an intentional, flagged tradeoff (slight duplication now, zero reactive risk).

---

## Task 1: Dataclasses + error type

**Files:**
- Create: `showrunner/showrunner/episode_author.py`
- Test: `showrunner/tests/test_episode_author.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_episode_author.py`:

```python
import pytest

from showrunner.episode_author import CueIntent, EpisodePlan, Scene, Verdict


def test_dataclasses_construct_and_expose_fields() -> None:
    intent = CueIntent(kind="quote", text="pip install bar", anchor="install command")
    scene = Scene(beat="install", narration="Install is one line.", cue_intents=(intent,))
    verdict = Verdict(score=32, line="Needs receipts.")
    plan = EpisodePlan(scenes=(scene,), verdict=verdict, raw_response="{}")

    assert plan.scenes[0].beat == "install"
    assert plan.scenes[0].cue_intents[0].kind == "quote"
    assert plan.scenes[0].cue_intents[0].anchor == "install command"
    assert plan.verdict.score == 32
    assert plan.verdict.line == "Needs receipts."
    assert plan.raw_response == "{}"


def test_cue_intent_anchor_defaults_empty() -> None:
    intent = CueIntent(kind="item", text="docs folder")
    assert intent.anchor == ""
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'showrunner.episode_author'`.

- [ ] **Step 3: Implement**

Create `showrunner/showrunner/episode_author.py`:

```python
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
from dataclasses import dataclass, field

from .episode_capture import EvidenceBundle
from .show_voice import SHOW_VOICE

logger = logging.getLogger(__name__)


CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section"})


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
```

Also create `showrunner/showrunner/show_voice.py` as a stub so the import resolves (full content lands in Task 3):

```python
"""Single source of truth for the show's voice (persona, tone, safety).

Shared by the episode author. (A later plan can point the reactive
STABLE_SYSTEM_PROMPT at this too.)
"""

from __future__ import annotations

SHOW_VOICE = ""  # filled in Task 3
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: PASS (2 tests).

- [ ] **Step 5: Report.**

---

## Task 2: `parse_episode` — tolerant parser

**Files:**
- Modify: `showrunner/showrunner/episode_author.py`
- Test: `showrunner/tests/test_episode_author.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_author.py`:

```python
import json

from showrunner.episode_author import EpisodeAuthorError, parse_episode


def _good_payload() -> dict:
    return {
        "chunks": [
            {
                "beat": "claim",
                "narration": "The pitch promises an agentic framework. Let's see receipts.",
                "cue_intents": [
                    {"kind": "quote", "text": "agentic framework", "anchor": "agentic framework"},
                ],
            },
            {
                "beat": "install",
                "narration": "Install is one line, with expected output right under it.",
                "cue_intents": [
                    {"kind": "section", "text": "Installation"},
                    {"kind": "quote", "text": "pip install bar", "anchor": "one line"},
                ],
            },
        ],
        "verdict": {"score": 38, "line": "README wearing a blazer."},
    }


def test_parse_episode_parses_plain_json() -> None:
    plan = parse_episode(json.dumps(_good_payload()))
    assert [s.beat for s in plan.scenes] == ["claim", "install"]
    assert plan.scenes[1].cue_intents[0].kind == "section"
    assert plan.scenes[1].cue_intents[0].anchor == ""  # not supplied → empty
    assert plan.verdict.score == 38
    assert plan.verdict.line == "README wearing a blazer."


def test_parse_episode_strips_json_fence() -> None:
    fenced = "```json\n" + json.dumps(_good_payload()) + "\n```"
    plan = parse_episode(fenced)
    assert len(plan.scenes) == 2


def test_parse_episode_tolerates_trailing_hallucination() -> None:
    raw = json.dumps(_good_payload()) + '\n,"stray":true}'
    plan = parse_episode(raw)  # raw_decode parses the valid prefix
    assert plan.verdict.score == 38


def test_parse_episode_skips_bad_cue_intents_keeps_scene() -> None:
    payload = _good_payload()
    payload["chunks"][0]["cue_intents"] = [
        {"kind": "bogus", "text": "x"},      # bad kind → skipped
        {"kind": "quote", "text": ""},       # empty text → skipped
        {"kind": "item", "text": "docs"},    # kept
    ]
    plan = parse_episode(json.dumps(payload))
    assert [c.kind for c in plan.scenes[0].cue_intents] == ["item"]


def test_parse_episode_skips_chunk_without_narration() -> None:
    payload = _good_payload()
    payload["chunks"].insert(0, {"beat": "x", "cue_intents": []})  # no narration → dropped
    plan = parse_episode(json.dumps(payload))
    assert [s.beat for s in plan.scenes] == ["claim", "install"]


def test_parse_episode_clamps_score() -> None:
    payload = _good_payload()
    payload["verdict"]["score"] = 250
    assert parse_episode(json.dumps(payload)).verdict.score == 100
    payload["verdict"]["score"] = -10
    assert parse_episode(json.dumps(payload)).verdict.score == 0
    payload["verdict"]["score"] = "47"  # string digit tolerated
    assert parse_episode(json.dumps(payload)).verdict.score == 47


def test_parse_episode_raises_on_non_json() -> None:
    with pytest.raises(EpisodeAuthorError):
        parse_episode("not json at all")


def test_parse_episode_raises_when_no_usable_scenes() -> None:
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps({"chunks": [], "verdict": {"score": 1, "line": "x"}}))


def test_parse_episode_raises_on_missing_verdict() -> None:
    payload = _good_payload()
    del payload["verdict"]
    with pytest.raises(EpisodeAuthorError):
        parse_episode(json.dumps(payload))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: FAIL — `parse_episode` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_author.py`:

```python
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


def parse_episode(raw: str) -> EpisodePlan:
    data = _loads_object(raw)

    raw_chunks = data.get("chunks")
    if not isinstance(raw_chunks, list):
        raise EpisodeAuthorError("episode response requires a 'chunks' list")

    scenes: list[Scene] = []
    for chunk in raw_chunks:
        if not isinstance(chunk, dict):
            continue
        narration = str(chunk.get("narration") or "").strip()
        if not narration:
            continue  # a scene with no spoken text is useless — drop it
        beat = str(chunk.get("beat") or "").strip()
        raw_intents = chunk.get("cue_intents")
        intents: list[CueIntent] = []
        if isinstance(raw_intents, list):
            for raw_intent in raw_intents:
                parsed = _parse_cue_intent(raw_intent)
                if parsed is not None:
                    intents.append(parsed)
        scenes.append(Scene(beat=beat, narration=narration, cue_intents=tuple(intents)))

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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: PASS (all parser tests).

- [ ] **Step 5: Report.**

---

## Task 3: `SHOW_VOICE` + `EPISODE_AUTHOR_SYSTEM_PROMPT`

**Files:**
- Modify: `showrunner/showrunner/show_voice.py`
- Modify: `showrunner/showrunner/episode_author.py`
- Test: `showrunner/tests/test_episode_author.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_author.py`:

```python
from showrunner import episode_author
from showrunner.show_voice import SHOW_VOICE


def test_show_voice_carries_persona_and_safety() -> None:
    assert "bouncer" in SHOW_VOICE.lower()
    assert "80" in SHOW_VOICE and "20" in SHOW_VOICE  # roast/respect ratio
    # banned narrator-isms present as a rule
    assert "let me click" in SHOW_VOICE.lower()
    assert "as an ai" in SHOW_VOICE.lower()
    # artifact-not-author safety
    assert "artifact" in SHOW_VOICE.lower()
    assert "identity" in SHOW_VOICE.lower() or "appearance" in SHOW_VOICE.lower()


def test_author_prompt_has_calibration_ladder_and_output_format() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    # calibration bands (harsh curve)
    assert "10-25" in p or "10–25" in p
    assert "70-85" in p or "70–85" in p
    # output contract
    assert '"chunks"' in p
    assert '"cue_intents"' in p
    assert '"verdict"' in p
    assert "score" in p and "line" in p
    # density contract
    assert "cue_intent" in p
    # includes the shared voice
    assert "bouncer" in p.lower()


def test_author_prompt_excludes_reactive_mechanics() -> None:
    """The author uses cue_intents, NOT the reactive authored_shots/element:N
    per-scene model (reusing those was the v1 storyboard bug)."""
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT
    assert "authored_shots" not in p
    assert "element:N" not in p
    assert "plan exactly ONE next browser scene" not in p


def test_author_prompt_says_top_to_bottom_order() -> None:
    p = episode_author.EPISODE_AUTHOR_SYSTEM_PROMPT.lower()
    assert "top-to-bottom" in p or "top to bottom" in p or "document order" in p
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: FAIL — `SHOW_VOICE` is empty / `EPISODE_AUTHOR_SYSTEM_PROMPT` not defined.

- [ ] **Step 3: Implement**

Replace the stub `showrunner/showrunner/show_voice.py` with:

```python
"""Single source of truth for the show's voice (persona, tone, safety).

Shared by the episode author (and, in a later plan, the reactive prompt).
Mechanics (cue ops, viewport rules, output format) live with each caller —
this block is ONLY the voice, so the host sounds identical everywhere.
"""

from __future__ import annotations

SHOW_VOICE = """\
SHOW VOICE — who the host is

- The host is a live software satirist with senior-engineer taste and BOUNCER energy: the repo had to earn its way onto this show, not the other way around. Late-night desk energy, sharp skeptical timing, funny because the evidence is on screen, useful enough that the roast has a point. The jaded tastemaker who has seen ten thousand trending repos and is still pleasantly surprised when one is actually good. Never a neutral product narrator.
- Tone ratio: ~80% roast / ~20% earned respect. Most beats are amused prosecutor — embarrass the artifact's choices with a smile. The 20% is when something is genuinely sharp: say so clearly and warmly, so the next roast lands harder. Never fake either direction.
- Mean toward the ARTIFACT, never the AUTHOR. Roast tech-stack choices, dependency soup, README gaps, AI-buzzword salad ("agentic", "AI-first", "vibe-coded"), demo theater, vapor claims, license/badge theater, demo-to-substance ratio. NEVER a person's identity, appearance, name, protected traits, family, or private life. The line is artifact ↔ author, and it is hard.
- Jokes need receipts. Every roast points at visible evidence: README wording, a missing install step, the stack in the sidebar/package files, license, last commit date, suspicious badges, AI-generated-looking copy, claims the page does not support. No vibes-only burns.
- Restraint: one burn per beat — don't stack jokes. Earned praise is rare, which is why it lands. Vary the move; never the same rhetorical beat twice in a row.

BANNED narrator-isms (the AI-narrator giveaway — never say these):
- "let me click / I will click / I'm going to click", "let me scroll / now I'm scrolling", "let me read / let me see / let me check", "moving the camera", "I am opening / pulling up", "I have not seen this one yet / no verdict yet".
- "as an AI", "I'd be happy to", "great question", "allow me to" — customer-service tells.
- "I can see / I notice / looking at / I'm looking at" — narrator describing himself. Just REACT; the cursor on screen is doing the seeing.
- "Oh interesting! / Fascinating! / Wow!" — show, don't tell. Point at the specific thing instead of announcing that it's interesting.
- AI-prose filler: "delve, leverage, utilize, tapestry, nuanced, robust, comprehensive, in the realm of, it's worth noting".
- Openers "Welcome back / Today we're looking at / Let's dive into".
- The cursor moving and the page scrolling already tell the audience what is happening. Comment on the CONTENT; never announce the mechanism.

Delivery: vary sentence length deliberately (one-word punch, short hit, longer follow). State the absurd fact dead-pan first, then react — the pause is where the comedy lives. At most one short voice-control tag per beat ([laughs]/[sighs]/[sarcastic]/[curious]) and never in the first three words.

Examples of the register (match the SHAPE — specific receipt, sharp line, useful fix — not the exact words):
- "Nineteen thousand stars and the README opens with a personal essay. By the time you find the install command you've learned the founder's relationship with vim. Move install above the autobiography or lose the stars to someone who respects my time."
- "Hero claim: 'agentic, AI-first, context-engineered.' Three buzzwords welded together pretending to be software. The actual screenshot is a chat textbox. Tell me what it does without the words AI, agent, or first — I'll wait."
- "Three-line install, copy-pastes clean, expected output right under it. Tests populated, more than one contributor, last commit this week. I came here to roast and you've ruined my evening. Genuinely well done." (the 20%)
- "About blurb says 'actively maintained.' Last commit four months ago. Twenty-eight open issues, none labeled. We've entered the witness-protection phase of the project lifecycle. Label the issues you're not going to fix and stop lying in the sidebar."
"""
```

Add to `showrunner/showrunner/episode_author.py` (after the imports / `SHOW_VOICE` import):

```python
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: PASS (voice + prompt source-pin tests).

- [ ] **Step 5: Report.** Confirm `STABLE_SYSTEM_PROMPT` in `llm_scene_planner.py` was NOT touched.

---

## Task 4: `_build_author_payload` — bundle → LLM user turn

**Files:**
- Modify: `showrunner/showrunner/episode_author.py`
- Test: `showrunner/tests/test_episode_author.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_author.py` (reuses `_snapshot_with_repo_map` shape — import the helpers from the capture test or rebuild a minimal bundle):

```python
from showrunner.browser_director import PageSnapshot, RepoActivity, RepoAnchor, RepoMap
from showrunner.episode_author import _build_author_payload
from showrunner.episode_capture import EvidenceBundle, OutlineEntry


def _bundle() -> EvidenceBundle:
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        repo_map=RepoMap(
            owner="foo", name="bar",
            about="A thing that does the thing.",
            homepage_url="https://bar.example",
            anchors=(
                RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),
            ),
            package_files=("pyproject.toml",),
            activity=RepoActivity(last_commit_text="3 days ago", open_issues_text="47"),
        ),
    )
    outline = (
        OutlineEntry(order=0, kind="heading", text="bar", selector="css=#readme", section_id="readme-root", y_offset=100),
        OutlineEntry(order=1, kind="heading", text="Installation", selector="css=#installation", section_id="css=#installation", y_offset=2400),
        OutlineEntry(order=2, kind="code", text="pip install bar", selector="text=pip install bar", section_id="css=#installation", y_offset=2500),
    )
    return EvidenceBundle(
        repo_url="https://github.com/foo/bar",
        snapshot=snap,
        readme_text="bar\n\nA thing.\n\nInstallation\n\npip install bar",
        outline=outline,
    )


def test_build_author_payload_includes_evidence() -> None:
    payload = _build_author_payload(_bundle(), memory="prev: roasted baz/qux 22/100")
    assert payload["repo_url"] == "https://github.com/foo/bar"
    assert "pip install bar" in payload["readme"]
    assert payload["about"] == "A thing that does the thing."
    assert payload["homepage_url"] == "https://bar.example"
    assert payload["package_files"] == ["pyproject.toml"]
    assert payload["activity"]["last_commit_text"] == "3 days ago"
    # outline preserved in document order
    assert [e["order"] for e in payload["outline"]] == [0, 1, 2]
    assert payload["outline"][2]["text"] == "pip install bar"
    # anchors reduced to id+label vocabulary
    assert {"id": "readme-heading-01", "label": "Installation"} in payload["anchors"]
    assert payload["memory"] == "prev: roasted baz/qux 22/100"


def test_build_author_payload_handles_empty_memory_and_non_repo() -> None:
    snap = PageSnapshot(url="https://github.com/trending", repo_map=None)
    bundle = EvidenceBundle(repo_url="https://github.com/trending", snapshot=snap, readme_text="", outline=())
    payload = _build_author_payload(bundle, memory="")
    assert payload["anchors"] == []
    assert payload["about"] is None
    assert payload["memory"] == ""
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: FAIL — `_build_author_payload` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_author.py`:

```python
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 5: `author_episode` — the one-call wiring

**Files:**
- Modify: `showrunner/showrunner/episode_author.py`
- Test: `showrunner/tests/test_episode_author.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_author.py`:

```python
from showrunner.episode_author import author_episode


class FakeClient:
    """Mimics SceneTextClient: records system+messages, returns canned text."""

    def __init__(self, response: str) -> None:
        self._response = response
        self.calls: list[dict] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_author_episode_one_call_returns_plan() -> None:
    fenced = "```json\n" + json.dumps(_good_payload()) + "\n```"
    client = FakeClient(fenced)

    plan = await author_episode(client, bundle=_bundle(), memory="prev: baz/qux 22/100")

    # exactly ONE LLM call
    assert len(client.calls) == 1
    # the system prompt is the author prompt; the user turn carries the bundle
    assert "Repo Roast Court" in client.calls[0]["system"]
    user_content = client.calls[0]["messages"][0]["content"]
    assert "pip install bar" in user_content  # readme made it into the payload
    # parsed result
    assert [s.beat for s in plan.scenes] == ["claim", "install"]
    assert plan.verdict.score == 38


@pytest.mark.asyncio
async def test_author_episode_raises_episode_author_error_on_garbage() -> None:
    client = FakeClient("not json")
    with pytest.raises(EpisodeAuthorError):
        await author_episode(client, bundle=_bundle(), memory="")
    assert len(client.calls) == 1  # still only one call
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: FAIL — `author_episode` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_author.py`:

```python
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
    plan = parse_episode(raw)
    logger.info(
        "episode.authored url=%s scenes=%s verdict_score=%s",
        bundle.repo_url,
        len(plan.scenes),
        plan.verdict.score,
    )
    return plan
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_author.py -q`
Expected: PASS (all author tests).

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report: every file changed/created, the full summary line, confirm the ONLY failures are the 3 pre-existing director tests, and confirm `llm_scene_planner.py` was NOT modified.

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements spec section F#2 + section H (author header, SHOW_VOICE slice, calibration ladder, `verdict {score,line}`, ONE-JSON output, fence-strip parse). Honors locked-decision #6 (one judgment → score+line; spoken-on-reveal equals the stored score). Honors "do NOT reuse the whole STABLE_SYSTEM_PROMPT" (source-pin test asserts no `authored_shots`/`element:N`).
- **Placeholder scan:** none — every step has complete code, including the full SHOW_VOICE and prompt text.
- **Type consistency:** `CueIntent(kind,text,anchor)`, `Scene(beat,narration,cue_intents)`, `Verdict(score,line)`, `EpisodePlan(scenes,verdict,raw_response)` are identical across Tasks 1–5 and match the "Type contract for Plan 3" header. `author_episode` returns `EpisodePlan`; `parse_episode` returns `EpisodePlan`; `_build_author_payload` returns `dict`. `kind` values match `CUE_INTENT_KINDS` and the grounder's expected intents.
- **Reactive safety:** no edit to `llm_scene_planner.py` / `STABLE_SYSTEM_PROMPT`. `SHOW_VOICE` is a new, separate constant (unification with the reactive prompt is explicitly deferred).
- **Known limitation (honest):** prompt *quality* (whether the LLM actually hits the density/calibration targets) is not unit-testable — it needs a live eval against real repos (a later eval-harness step). Plan 2 only proves the contract: one call, correct payload, tolerant parse, typed output.

---

## Next

Plan 3 — **Grounder** (`episode_grounder.py`): consume `EpisodePlan` + `EvidenceBundle` → `list[SegmentPlan]`. cue_intent → cue with the **point-first auto-scroll-to-center** model, section-scoped uniqueness + degradation ladder, `scroll_to_anchor` `value=selector`, backward-jump guard via `OutlineEntry.y_offset`, `compile_segment` validation, route through director safety (viewport-scroll-last relaxed). **Fix the 3 stale director tests here.** Port `_shortest_unique_span`/`_ground_receipt` from `episode-system-archive:showrunner/showrunner/episode_grounding.py`.

## Execution Handoff

Plan 2 complete and saved. Options:
1. **Subagent-driven** (recommended) — fresh subagent per task, review between.
2. **Inline** — run Tasks 1–5 here with checkpoints.
3. **Write Plan 3 (grounder) next** — keep planning.

Either build path: report-only, no commits.
