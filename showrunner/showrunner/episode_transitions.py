"""Mini-episode authors for the 4 transition kinds.

Each is a one-shot LLM call (NOT streamed) producing 1-2 Scenes with
page-changing cue_intents. All four prompts inherit SHOW_VOICE from
show_voice.py so transition narration matches roast narration.

CALLBACK is never returned as a primary source kind by the loop's
selector — it's invoked from Phase B to produce a prepended scene that
acknowledges duplicate chat submissions before the primary transition
runs.

On any author/parse failure, the dispatch returns a templated scene so
the page transition still fires. The template strings are intentionally
short and bouncer-voiced (no presenter-prose) — they're only seen when
the real LLM call failed.
"""

from __future__ import annotations

import enum
import json
import logging
from dataclasses import dataclass

from .episode_author import (
    EpisodeAuthorError,
    Scene,
    _loads_object,
    _parse_scene_dict,
)
from .show_ledger import EpisodeSummary
from .show_voice import SHOW_VOICE
from .trending_map import TrendingMap

logger = logging.getLogger(__name__)


class TransitionKind(str, enum.Enum):
    DIRECT_ACK = "direct_ack"
    GOOGLE_ACK = "google_ack"
    CALLBACK = "callback"
    TRENDING_BROWSE = "trending_browse"


@dataclass(frozen=True)
class TransitionContext:
    kind: TransitionKind
    submitter: str | None
    target_repo_slug: str | None
    target_repo_url: str | None
    prior_summary: EpisodeSummary | None
    collapsed_submitters: tuple[str, ...]
    trending_map: TrendingMap | None
    memory: str
    # 2026-05-28 (rev 2): raw recent chat messages from the vibe buffer
    # flush. Up to ~15 most-recent message texts when chat is calm; or
    # a single-element tuple containing a paragraph SUMMARY when chat
    # is going crazy (>30 messages over the window — the autonomous
    # loop's `_flush_chat_vibe` handles the routing). OPTIONAL context
    # the author may glance at; never an instruction and never a 1:1
    # reply to chat. None when buffer is empty or summarizer failed.
    # Earlier (rev 1) version was a one-word tag (chat_vibe: str) — too
    # lossy, replaced with raw messages so the author can use specific
    # phrases as material when they land.
    chat_messages: tuple[str, ...] | None = None


_SYSTEM_HEADERS: dict[TransitionKind, str] = {
    TransitionKind.DIRECT_ACK: (
        "You are the host of Repo Roast Court. Author ONE transition scene that "
        "moves the avatar into the next repo. Kind: DIRECT_ACK. The visible "
        "browser will navigate at the end of this narration; your job is the "
        "one-line bouncer take that bridges into the roast. 18-22 seconds of "
        "speech. End with a `section` or `item` cue_intent anchored late."
    ),
    TransitionKind.GOOGLE_ACK: (
        "You are the host of Repo Roast Court. Author ONE transition scene that "
        "narrates a Google-search handoff. Kind: GOOGLE_ACK. The browser opens "
        "a new tab, types the repo name, and clicks the result. Your narration "
        "covers the search motion — 18-22 seconds, bouncer voice, mention the "
        "submitter by name. End with an `item` cue_intent anchored late."
    ),
    TransitionKind.CALLBACK: (
        "You are the host of Repo Roast Court. The chat user(s) submitted a "
        "repo we already roasted. Author ONE short callback scene (10-14 sec) "
        "that names the submitter(s), references the prior verdict in one "
        "phrase, and moves on. No new roast — this is acknowledgement only. "
        "NO page-changing cue (the primary transition handles that)."
    ),
    TransitionKind.TRENDING_BROWSE: (
        "You are the host of Repo Roast Court. Chat is quiet. Author TWO "
        "scenes: (1) a 18-22s browse scene that lands the avatar on "
        "github.com/trending, (2) a 16-20s pick scene that names the chosen "
        "repo by its headline_text and ends with an `item` cue on that exact "
        "headline so the click lands on the card. Pick from the supplied "
        "trending_map — do NOT invent a repo not in the list.\n\n"
        "CUE DENSITY ON TRENDING PAGE (mandatory): the trending page is one "
        "long list of cards — the cursor MUST point at every repo you name "
        "in narration. For each repo you mention by its headline_text in the "
        "browse OR pick scene, emit ONE `item` cue_intent whose `text` is "
        "EXACTLY that headline_text (substring match against the page). "
        "If you name 3 repos, emit 3 point cues. The viewers should always "
        "see the cursor on whichever card you're talking about. Failing to "
        "point feels like the avatar is hallucinating — even if the words "
        "are accurate.\n\n"
        "ANCHOR TIMING (hard rule): every cue's `anchor` MUST be the phrase "
        "where the audience HEARS the thing being shown. Cursor/scroll/click "
        "cues MOVE the viewport — anchor them at the FIRST mention of the "
        "target in narration, NEVER at a later phrase that describes the "
        "action. WRONG: anchor `item` at 'rank eight' when narration already "
        "named 'Microsoft' 8 words earlier — cursor lands 3s late on the "
        "wrong card. RIGHT: anchor at 'Microsoft' so the cursor lands as "
        "the avatar names it. The browse scene's `back`/`navigate` page-"
        "change cue is the exception: it fires automatically EARLY in "
        "narration (the grounder handles that). For your `item` cues, "
        "anchor at the FIRST mention of each repo's name.\n\n"
        "HARD LENGTH RULE (verified live 2026-05-28): each narration MUST be "
        "≤55 spoken words (≤300 chars). Longer narrations are rejected by the "
        "speech-length validator and the entire transition silently drops, "
        "killing the next episode's navigation. DO NOT enumerate every repo "
        "you see on /trending in the browse scene — name 1-3, then the "
        "pivot. The pick scene names ONE repo and a beat about why.\n\n"
        "ANTI-REPEAT OPENER (verified live 2026-05-28 — the model used the "
        "SAME opener in 6 of 9 trending transitions in one run): "
        "DO NOT open the browse scene with any of these canned phrases:\n"
        "  - 'GitHub trending today is basically a support group'\n"
        "  - 'GitHub trending today is basically a skill-file convention'\n"
        "  - 'Trending today is basically a'\n"
        "  - 'Chat is quiet'\n"
        "Vary the opening every episode. Lead with a CONCRETE observation "
        "about ONE specific trending entry (name + a beat about it), then "
        "pivot to your pick. Examples of good openers:\n"
        "  - 'Microsoft dropping a file-converter at rank eight — that's "
        "the only thing on this list with a corporate parent.'\n"
        "  - 'Rank one is a Chinese AI video tool with a Mandarin tagline. "
        "The runners-up are five prompt files in a trench coat.'\n"
        "  - 'Three repos here are literally just shell scripts telling "
        "Claude to behave. Bold premise. Let's see if any of them ship.'\n"
        "The point: never start the same way twice. The audience is "
        "watching multiple episodes — boilerplate openers kill the show."
    ),
}


# Strict JSON output contract for the transition author. The body of the
# system prompt above sounds like creative-writing instructions ("Author
# ONE/TWO scenes…"); without an explicit format rule the model defaults to
# markdown like `**SCENE 1 — BROWSE (18-22s)**\n\nText…` and the JSON
# parser raises (verified live 2026-05-28: 4 consecutive parse_failed
# events across one run). Same shape episode_author.py uses for the
# big roast call — proven to keep the model in JSON.
_TRANSITION_OUTPUT_FORMAT = """\
OUTPUT FORMAT — return EXACTLY ONE JSON object, no markdown, no code fences, no commentary, no headers, no preamble:
{
  "scenes": [
    {
      "beat": "ack|callback|browse|pick",
      "narration": "the spoken text for this scene",
      "cue_intents": [
        {"kind": "quote|item|link|section", "text": "<exact visible on-page text/label>", "anchor": "<phrase within THIS narration where the cursor should land>"}
      ]
    }
  ]
}

Hard rules:
- The response MUST start with `{` and end with `}` — nothing before, nothing after.
- DO NOT wrap the JSON in ```json``` fences.
- DO NOT prepend scene labels like `**SCENE 1**` or `---` separators. Those go INSIDE the narration string if you want them spoken (you probably don't).
- TRENDING_BROWSE requires EXACTLY 2 scenes in the array (browse, then pick). Other kinds emit 1 scene.
- Every `cue_intents[i].text` must be a substring that appears on the visible page (in trending_entries.headline_text / repo_slug for the pick scene; in the visible chrome for ack scenes). DO NOT invent text.
- `anchor` must be a substring of THAT scene's narration.
"""


_TEMPLATE_FALLBACKS: dict[TransitionKind, str] = {
    TransitionKind.DIRECT_ACK: (
        "Next one is up. The receipts decide this fast — install command, examples, "
        "and whether the README is honest about what runs."
    ),
    TransitionKind.GOOGLE_ACK: (
        "{submitter} dropped a repo. Let's let the search engine do the navigating "
        "for once. Pitch versus product on stream, one URL away."
    ),
    TransitionKind.CALLBACK: (
        "{submitters_list} — we already did this one. Score stands. Moving on."
    ),
    TransitionKind.TRENDING_BROWSE: (
        "Chat is quiet. Let's see what's hot today — receipts decide which one earns a beat."
    ),
}


def _build_user_payload(ctx: TransitionContext) -> dict:
    payload: dict = {
        "kind": ctx.kind.value,
        "submitter": ctx.submitter,
        "target_repo_slug": ctx.target_repo_slug,
        "target_repo_url": ctx.target_repo_url,
        "memory": ctx.memory,
        # Optional recent chat messages (raw texts or one-paragraph summary).
        # None when no signal worth surfacing.
        "chat_messages": list(ctx.chat_messages) if ctx.chat_messages else None,
    }
    if ctx.kind is TransitionKind.CALLBACK and ctx.prior_summary is not None:
        payload["prior_summary"] = {
            "repo": ctx.prior_summary.repo,
            "score": ctx.prior_summary.score,
            "verdict_line": ctx.prior_summary.verdict_line,
        }
        payload["collapsed_submitters"] = list(ctx.collapsed_submitters[:3])
    if ctx.kind is TransitionKind.TRENDING_BROWSE and ctx.trending_map is not None:
        payload["trending_entries"] = [
            {
                "rank": e.rank, "repo_slug": e.repo_slug,
                "headline_text": e.headline_text,
                "description": e.description, "language": e.language,
            }
            for e in ctx.trending_map.entries[:15]
        ]
        payload["trending_period"] = ctx.trending_map.period
    return payload


def _parse_response(raw: str, kind: TransitionKind) -> tuple[Scene, ...]:
    data = _loads_object(raw)
    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list):
        raise EpisodeAuthorError("transition response requires a 'scenes' list")
    scenes: list[Scene] = []
    for chunk in raw_scenes:
        s = _parse_scene_dict(chunk)
        if s is not None:
            scenes.append(s)
    if not scenes:
        raise EpisodeAuthorError("transition produced no usable scenes")
    if kind is TransitionKind.TRENDING_BROWSE and len(scenes) < 2:
        raise EpisodeAuthorError("trending_browse must produce 2 scenes")
    return tuple(scenes)


def _template_scene(ctx: TransitionContext) -> Scene:
    template = _TEMPLATE_FALLBACKS[ctx.kind]
    submitter = ctx.submitter or "they"
    submitters_list = ", ".join(ctx.collapsed_submitters[:3]) or submitter
    narration = template.format(submitter=submitter, submitters_list=submitters_list)
    return Scene(beat=ctx.kind.value, narration=narration, cue_intents=())


async def author_transition(client, ctx: TransitionContext) -> tuple[Scene, ...]:
    """Dispatch to the kind-specific prompt; on any failure, return template."""
    system = (
        _SYSTEM_HEADERS[ctx.kind]
        + "\n\n"
        + SHOW_VOICE
        + "\n\n"
        + _TRANSITION_OUTPUT_FORMAT
    )
    payload = _build_user_payload(ctx)

    try:
        raw = await client.complete(
            system=system,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
    except Exception as e:  # noqa: BLE001 - transitions must never raise to the loop
        logger.warning(
            "episode.transition_authored kind=%s status=client_raise err=%s",
            ctx.kind.value, str(e)[:120],
        )
        return (_template_scene(ctx),)

    try:
        scenes = _parse_response(raw, ctx.kind)
    except EpisodeAuthorError as e:
        logger.warning(
            "episode.transition_authored kind=%s status=parse_failed err=%s raw=%r",
            ctx.kind.value, str(e)[:120], raw[:200],
        )
        return (_template_scene(ctx),)

    # Observability for the trending-opener anti-repeat (added 2026-05-28).
    # The prompt now bans a handful of canned openers ("GitHub trending today
    # is basically a…", "Chat is quiet"). The LLM USUALLY listens, but when
    # it doesn't we want to know — without this log, a regression in opener
    # variety would surface only after an operator scrubs many runs by hand.
    # Doesn't reject the scene (the template fallback is also a single
    # canned phrase, which doesn't help variety — soft warning + observe).
    if ctx.kind is TransitionKind.TRENDING_BROWSE and scenes:
        opener = (scenes[0].narration or "")[:100].lower()
        BANNED_PREFIXES = (
            "github trending today is basically a support group",
            "github trending today is basically a skill",
            "trending today is basically a",
            "chat is quiet",
        )
        for banned in BANNED_PREFIXES:
            if banned in opener:
                logger.warning(
                    "episode.transition_banned_opener kind=%s banned=%r "
                    "narration=%r",
                    ctx.kind.value, banned, scenes[0].narration[:120],
                )
                break

    logger.info(
        "episode.transition_authored kind=%s status=ok scenes=%s",
        ctx.kind.value, len(scenes),
    )
    return scenes
