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
short and in-voice (no presenter-prose) — they're only seen when
the real LLM call failed.
"""

from __future__ import annotations

import enum
import json
import logging
import re
from dataclasses import dataclass, replace as _dc_replace

from .episode_author import (
    EpisodeAuthorError,
    Scene,
    _loads_object,
    _parse_scene_dict,
)
from .segment_plan import humanize_repo_slugs
from .show_ledger import EpisodeSummary
from .show_voice import SHOW_VOICE
from .trending_map import TrendingMap

logger = logging.getLogger(__name__)


# Deterministic bridge enforcement (Fix 1, 2026-05-31). Prompt-only bridging
# failed live: the browse scene spoke "Cursor plugins gets a 38" while the
# prior verdict in the request was galilai-group/stable-worldmodel 62 — the LLM
# pulled a stale verdict from `memory` instead of `prior_summary`. So we
# OVERWRITE the browse scene's opening with a bridge built from prior_summary;
# the model no longer gets to choose the prior verdict.
# Spoken aloud by TTS — every string here must read naturally. NO on-screen-
# label syntax ("{repo}: {score}") and never glue a raw digit beside a spelled
# number. TTS pronounces a bare digit fine ("a 62" → "a sixty-two"); a colon
# label does not. (2026-06-01 audit.)
_BRIDGE_TEMPLATES = (
    "{repo} took a {score}, and the score stands.",
    "{repo} closed out at {score}.",
    "{repo} landed at {score}, and that's the verdict.",
)


def _dedupe_preserve_order(items: "tuple[str, ...] | list[str]") -> list[str]:
    """Dedupe handles/strings keeping first-seen order, case-insensitively, so a
    viewer who drops several repos isn't named twice ('heyular, heyular')."""
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        k = (it or "").strip().lower()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(it.strip())
    return out


def _humanize_prior_repo(slug: str) -> str:
    """Display-cased repo name for the spoken bridge / callback.

    'galilai-group/stable-worldmodel' -> 'Stable Worldmodel',
    'codecrafters-io/build-your-own-x' -> 'Build Your Own X'. Tokens that
    already carry interior caps (acronyms / CamelCase like 'GPT', 'iOS') are
    left untouched so capitalize() doesn't mangle them."""
    slug = (slug or "").strip()
    if not slug:
        return "the last one"
    name = humanize_repo_slugs(slug, (slug,)).strip() or slug
    return " ".join(
        w if any(c.isupper() for c in w[1:]) else w.capitalize()
        for w in name.split()
    )


def _split_first_sentence(text: str) -> tuple[str, str]:
    m = re.search(r"^(.*?[.!?])\s+(.*)$", text.strip(), re.DOTALL)
    if m:
        return m.group(1), m.group(2)
    return text.strip(), ""


def force_prior_bridge(narration: str, prior_summary: EpisodeSummary | None) -> str:
    """Replace the browse scene's opening with a deterministic bridge built from
    `prior_summary` (repo + score). The LLM no longer chooses the prior verdict.

    If the narration has more than one sentence, the FIRST (the model's bridge
    attempt, per the prompt contract) is dropped and the deterministic bridge
    substituted; a single-sentence narration is preserved and the bridge is
    prepended. No-op when there's no prior verdict (first episode of the run)."""
    if prior_summary is None:
        return narration
    score = getattr(prior_summary, "score", None)
    if score is None:
        return narration
    repo = _humanize_prior_repo(getattr(prior_summary, "repo", ""))
    bridge = _BRIDGE_TEMPLATES[int(score) % len(_BRIDGE_TEMPLATES)].format(
        repo=repo, score=int(score)
    )
    first, rest = _split_first_sentence(narration or "")
    body = rest if rest else (narration or "").strip()
    return f"{bridge} {body}".strip() if body else bridge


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
    # Per-repo recall for a multi-repo callback collapse (2026-06-01): one
    # (humanized_repo, score, verdict_line) per already-roasted re-drop, so the
    # callback names EACH repo + its prior score instead of merging them into
    # one mention. Empty ⇒ single-repo callback uses `prior_summary` as before.
    collapsed_recall: tuple[tuple[str, int, str], ...] = ()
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
        "You are the host of Repo Roast. Author ONE transition scene that "
        "moves the avatar into the next repo. Kind: DIRECT_ACK. The visible "
        "browser will navigate at the end of this narration; your job is the "
        "one-line in-voice take that bridges into the roast (your full persona "
        "is in SHOW VOICE below). 18-22 seconds of "
        "speech. End with a `section` or `item` cue_intent anchored late."
    ),
    TransitionKind.GOOGLE_ACK: (
        "You are the host of Repo Roast. Author ONE transition scene that "
        "pivots into a viewer-submitted repo. Kind: GOOGLE_ACK (historical "
        "name; behaviour is now a DIRECT navigation — NO Google, NO search "
        "engine, NO new tab). The visible browser jumps straight to the repo. "
        "Do NOT narrate searching, googling, or typing a query — you already "
        "have the URL, you're just pulling it up. 18-22 seconds, in the host's "
        "voice (per SHOW VOICE below), "
        "mention the submitter by name. End with an `item` cue_intent anchored late."
    ),
    # NOTE (re-drop fork): CALLBACK is the DECLINE branch — it fires ONLY when
    # chat_allow_repeat is False (opt-in via --callback-on-duplicates), i.e. we
    # are NOT re-reviewing, so "score stands" is correct here. The DEFAULT
    # (chat_allow_repeat=True) re-roasts the re-drop instead, via GOOGLE_ACK +
    # chat_reactor._DROP_ACK_ROASTED ("running it back"). The two never fire for
    # the same row — the "score stands" here and "don't say it stands" there are
    # the two sides of one gate, not a contradiction.
    TransitionKind.CALLBACK: (
        "You are the host of Repo Roast. The chat user(s) submitted a "
        "repo we already roasted. Author ONE short callback scene (10-14 sec) "
        "that names the submitter(s), references the prior verdict in one "
        "phrase, and moves on. No new roast — this is acknowledgement only. "
        "NO page-changing cue (the primary transition handles that)."
    ),
    TransitionKind.TRENDING_BROWSE: (
        "You are the host of Repo Roast. Chat is quiet. Author TWO "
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
        "POINT ONLY AFTER THE BOARD LOADS (hard rule, 2026-06-03): the cursor "
        "cannot point at a trending card until the page has flipped to "
        "/trending — a repo named in the BRIDGE clause (before the flip) has "
        "its point cue silently DROPPED (it would fire on the previous repo's "
        "page). So the bridge mentions ONLY the repo we just finished; do NOT "
        "name (or point at) any NEW trending repo until AFTER you've pivoted to "
        "the board. Introduce each card you'll point at in the back-half of the "
        "browse narration, post-flip — never in the opening bridge clause.\n\n"
        "SPOKEN REPO NAMES (hard rule, 2026-05-31): NEVER speak the slug form "
        "in narration. Say 'Anthropic's Skills repo' / 'Cursor plugins' / "
        "'Build Your Own X', NOT 'anthropics / skills' / 'cursor / plugins' / "
        "'codecrafters-io / build-your-own-x' — the slash form sounds like a "
        "URL read aloud. Drop the owner when awkward; expand hyphens into "
        "words. This applies ONLY to narration: every `cue_intents[i].text` "
        "MUST still be the EXACT visible card text (the literal slug / "
        "headline_text), or the cursor lands nowhere.\n\n"
        "HARD LENGTH RULE: each narration MUST be ≤50 spoken words — the same "
        "ceiling as roast scenes. Over-length narration is deterministically "
        "trimmed to fit (protecting your pointing cues), but a trim can cost a "
        "beat, so write it ≤50. DO NOT enumerate every repo you see on /trending "
        "in the browse scene — name 1-3, then the pivot. The pick scene names "
        "ONE repo and a beat about why.\n\n"
        "CENTER ON THE PICK (hard rule, 2026-05-31): the browse scene exists "
        "to SET UP the chosen repo — not to shop around. Any OTHER repo you "
        "mention is a runner-up you are explicitly PASSING ON, and the browse "
        "scene MUST end by naming or teasing the CHOSEN repo (the exact one "
        "the pick scene commits to). The browse must never spend its airtime "
        "hyping a DIFFERENT repo and then pick another — e.g. if the pick is "
        "VoxCPM, do NOT make the browse about anthropics/skills or train-llm "
        "and then pick VoxCPM; dismiss those as not-it and land on VoxCPM. "
        "The pick scene OPENS by naming the chosen repo. A viewer must never "
        "be confused about which repo we actually chose.\n\n"
        "DON'T LOOP THE BROWSE (hard rule, 2026-06-03 — the show's worst tic): "
        "the SAME repo is stuck at the top of /trending run after run (e.g. "
        "'Money Printer Turbo'), and you keep opening every browse with the "
        "identical line about it — verbatim, 3x in one session. STOP. Do NOT "
        "default to rank 1 or the most prominent card as your dismissal; it's "
        "the laziest, most-repeated choice. Pick DIFFERENT, less-obvious "
        "runner-ups to pass on each time, or skip the runner-up dismissal "
        "ENTIRELY and go straight from the bridge to the chosen pick. NEVER "
        "reuse a browse opener, a runner-up, or a joke about a repo you "
        "dismissed in a recent browse (see `memory`). If the only fresh thing "
        "to say is about the pick, just say that — a tight browse beats a "
        "repeated one.\n\n"
        "BRIDGE FROM THE LAST VERDICT (hard rule, 2026-05-31): the show is "
        "continuous — do NOT hard-cut to a cold 'here's trending.' The browse "
        "scene's FIRST sentence MUST bridge from the episode we just finished "
        "back to the trending board, THEN pivot to the next repo. Use ONLY the "
        "`prior_summary` field (repo + score + verdict line) as the bridge "
        "source — NEVER pull a verdict from `memory`; memory is anti-repeat "
        "context only, and its scores belong to OLDER episodes. (The system also "
        "rewrites this opening deterministically from prior_summary, so a "
        "mismatched verdict here will be overwritten.) "
        "Shape: <close the last case in a clause> → <back to the board> "
        "→ <tease the pick>. Example: 'FlClash gets its sentence — back to the "
        "board, and Cursor is making noise again at rank two.' Keep the bridge "
        "to ONE short clause (it is NOT a recap, and it still counts toward the "
        "length rule below). If there is genuinely no prior verdict (the very "
        "first episode of the run, empty memory), skip the bridge and open "
        "directly on a concrete trending observation.\n\n"
        "ANTI-REPEAT OPENER (verified live 2026-05-28 — the model used the "
        "SAME opener in 6 of 9 trending transitions in one run): "
        "DO NOT open the browse scene with any of these canned phrases:\n"
        "  - 'GitHub trending today is basically a support group'\n"
        "  - 'GitHub trending today is basically a skill-file convention'\n"
        "  - 'Trending today is basically a'\n"
        "  - 'Chat is quiet'\n"
        "Vary the opening every episode. After the one-clause bridge above, "
        "lead with a CONCRETE observation about ONE specific trending entry "
        "(name + a beat about it), then pivot to your pick. Examples of good "
        "post-bridge openers:\n"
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
        "{submitter} dropped a repo. Pulling it up now — pitch versus product "
        "on stream, one URL away."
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
    if ctx.kind is TransitionKind.TRENDING_BROWSE and ctx.prior_summary is not None:
        # Issue 3 (2026-05-31): give the browse scene the STRUCTURED prior
        # verdict so its first sentence can bridge from it ("X got its
        # sentence — back to the board") instead of inferring it from memory
        # text. The BRIDGE FROM THE LAST VERDICT rule in the header uses this.
        payload["prior_summary"] = {
            "repo": ctx.prior_summary.repo,
            "score": ctx.prior_summary.score,
            "verdict_line": ctx.prior_summary.verdict_line,
        }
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
    submitter = ctx.submitter or "they"
    # Dedupe handles so a viewer who re-dropped several repos isn't named twice.
    deduped = _dedupe_preserve_order(ctx.collapsed_submitters[:3])
    submitters_list = ", ".join(deduped) or submitter
    # CALLBACK — spoken aloud, so build it to read naturally (2026-06-01 audit):
    if ctx.kind is TransitionKind.CALLBACK:
        # MULTI-repo recall: name EACH already-roasted re-drop + its prior score,
        # don't collapse to one ("…we already did Streamrank, a 32, and
        # hyperframes, a 41. They stand."). Digits read fine via TTS; no colon
        # label, and no verdict line here (it would double the number + run long).
        recall = [r for r in ctx.collapsed_recall if r and r[0]]
        if len(recall) >= 2:
            parts = [f"{repo}, a {int(score)}" for repo, score, _line in recall[:3]]
            joined = ", and ".join([", ".join(parts[:-1]), parts[-1]]) if len(parts) > 2 else " and ".join(parts)
            narration = f"{submitters_list}, we already did {joined}. They stand."
            return Scene(beat=ctx.kind.value, narration=narration, cue_intents=())
        # SINGLE-repo recall: use the verdict LINE (it speaks the number
        # naturally) — never prefix the raw "{repo}: {digit}" (that double-
        # pronounced the score: "Streamrank: 32. Thirty-two…").
        summary = ctx.prior_summary
        if summary is None and recall:
            rp, sc, ln = recall[0]
            class _S:  # lightweight shim so the block below is uniform
                repo = rp; score = sc; verdict_line = ln
            summary = _S()
        if summary is not None and getattr(summary, "score", None) is not None:
            repo = _humanize_prior_repo(getattr(summary, "repo", ""))
            line = (getattr(summary, "verdict_line", "") or "").strip()
            if line:
                narration = f"{submitters_list}, we already did {repo}. {line} Score stands."
            else:
                narration = f"{submitters_list}, we already did {repo}, a {int(summary.score)}. Score stands."
            return Scene(beat=ctx.kind.value, narration=narration, cue_intents=())
    template = _TEMPLATE_FALLBACKS[ctx.kind]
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
