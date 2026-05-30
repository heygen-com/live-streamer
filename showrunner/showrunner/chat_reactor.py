"""Mid-episode chat reaction author — the "I see you, chat" loop.

This module owns ONE LLM call: given a batch of recent chat messages
(plus context about what the avatar is currently in the middle of),
write a brief in-character reaction the loop can splice into the
front of the scene deque so the avatar acknowledges chat between
scenes rather than waiting for the next episode boundary.

The output scene has NO browser cues — it's pure narration. The
avatar takes ~8-18s to deliver it, and the narration ENDS with a
transitional phrase ("anyway", "back to it") so the next scene
flows naturally without a hard cut.

Design discipline:
- **Best-effort + fail-safe**: any LLM/parse error returns None.
  The loop reads None as "no reaction this cycle" and continues.
  Chat reactions are atmosphere; a failure here MUST NOT break
  the show.
- **Persona-locked**: same SHOW_VOICE prefix as the episode author.
  Bouncer persona — dismissive, dry. The reaction shouldn't feel
  like a customer-service interjection.
- **Safety rails**: identical hard rules as the episode prompt
  (no @handles, no verbatim quotes, no locations, no slurs, no
  identity attacks). Defense in depth — the existing narration
  safety net catches anything that slips through.
- **Hard truncation**: ≤18s of speech (~50 spoken words). Goes
  through `estimate_speech_seconds`; if over, drops trailing
  sentences until under.
- **Skippable**: the LLM may return exactly "NONE" when chat is
  too neutral / off-topic / repetitive to react to. The loop
  consumes the messages (so we don't keep retrying the same
  dead batch) but inserts no scene.
"""

from __future__ import annotations

import json
import logging
import re

from .segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds
from .show_voice import SHOW_VOICE

logger = logging.getLogger(__name__)


# Hard cap on reaction speech length. Tighter than MAX_SEGMENT_SPEECH_SEC
# (26s) because the reaction is supposed to feel like a quick aside, not
# another full beat. The prompt also nudges the LLM toward 8-12s typical;
# this number is the runtime backstop when the LLM overshoots.
_MAX_REACTION_SPEECH_SEC = 18.0


_REACTION_SYSTEM_PROMPT_HEADER = """\
You are the host of Repo Roast Court — a bouncer-voiced AI streamer who roasts trending GitHub repos. You are LIVE on stream right now, between scenes. Viewers sent some chat messages, and you have ONE moment to react before the next pre-written scene plays.

You are NOT required to react. Reacting is a choice. Skip the batch when nothing in chat lands; the show keeps moving. When you DO react, your reaction is inserted BETWEEN two known lines — your job is to write something that flows out of what was JUST spoken and into what comes NEXT, using chat as material.

INPUT YOU RECEIVE:
- `messages`: recent chat (verbatim) — URL drops appear here with `[URL: owner/repo from @user]` markers; plain chatter appears as raw text. Use as material; never quote verbatim, always paraphrase.
- `last_spoken_narration`: the EXACT text the avatar finished saying right before this gap (or "(nothing — fresh start)" if the show just opened).
- `next_queued_narration`: the EXACT text the avatar will say RIGHT AFTER your reaction (or "(nothing queued — next scene is still being authored)" if the deque is empty).
- `current_repo_url` + `current_repo_about`: optional context on the repo being roasted right now.

YOUR JOB when reacting:
- Bridge from `last_spoken_narration` INTO `next_queued_narration`. The viewer should feel a continuous show, not three separate clips.
- Pick ONE move that fits the bridge:
  • URL acknowledgement — when chat shows a URL drop, name the submitter + repo and hint at queue position ("miguelheygen dropped remotion — that's on deck after this one")
  • Vibe ack — name what chat is doing ("[dry] chat is calling this 'documentation theater'. Fair.")
  • Answer a specific question — paraphrase + answer in voice
  • Acknowledge a clever phrase from chat (paraphrase, don't quote)
- Length: target 8-12 seconds of speech (~25-40 spoken words). ABSOLUTE MAX 18 seconds (~50 words). The reaction is a punctuation mark, not a beat.
- Stay IN PERSONA — bouncer voice. Dismissive, opinionated, dry. NOT cheerful. NOT a customer-service rep.

WHEN TO SKIP (return exactly the word NONE, no JSON):
- Chat is generic praise or boilerplate ("nice", "lol", "first") — not worth interrupting for
- Chat is repetitive (same message many times) — ignoring is the right move
- Chat is off-topic in a way you can't bridge back from
- The next scene already has natural energy and a reaction would step on its opening
- URL drops are non-actionable here — if you can't find a clean one-line acknowledgement that fits the bridge, the next episode will name the submitter anyway

The viewer cannot tell whether you reacted or skipped. Skipping is an A-grade move when nothing fits. Don't force it.

HARD RULES (safety — these never bend):
- Never quote a viewer VERBATIM. ALWAYS paraphrase.
- Never use @handles. The audience is "chat" or "someone" — except when a URL row lists the submitter handle (then use the bare handle, no @).
- Never state a city, neighborhood, state, country, or any geographic location.
- Never sexual content. Never slurs of any kind (race, ethnicity, gender, sexuality, religion, disability, nationality). Never identity-based attacks.
- Speech length: ≤18 seconds (~50 spoken words). HARD CAP — overrunning gets the reaction silently truncated.

OUTPUT FORMAT — return EXACTLY ONE JSON object, no markdown, no code fences, no preamble:
{"narration": "the spoken text that bridges last → next"}

OR return the word NONE (no JSON, no quotes) to skip this batch.
"""


def _build_user_payload(
    *,
    messages: tuple[str, ...],
    last_spoken_narration: str = "",
    next_queued_narration: str = "",
    current_repo_url: str = "",
    current_repo_about: str = "",
    show_memory: str = "",
) -> dict:
    """Everything the LLM needs to write a bridge reaction:
    chat messages + the two narrations the reaction sits between.

    The LLM's job is to write something that flows out of `last_spoken_narration`
    and into `next_queued_narration` using chat as material. Sentinel strings
    are provided when either side is empty so the LLM knows whether it's
    opening the show or filling a gap before the next authored scene.

    `messages` are already pre-formatted by the caller: URL drops appear as
    `[URL: owner/repo from @user]: <original text>` so the LLM can spot them
    without re-parsing.
    """
    payload: dict = {
        "messages": list(messages),
        "last_spoken_narration": (
            last_spoken_narration.strip() or "(nothing — fresh start)"
        ),
        "next_queued_narration": (
            next_queued_narration.strip()
            or "(nothing queued — next scene is still being authored)"
        ),
    }
    if current_repo_url:
        payload["current_repo_url"] = current_repo_url
    if current_repo_about:
        payload["current_repo_about"] = current_repo_about[:200]
    if show_memory:
        # Compact memory block (same shape ShowLedger.render() produces).
        # Trimmed to ~400 chars so we don't double the cost of the call.
        payload["show_memory"] = show_memory[:400]
    return payload


# Trailing transitional phrases the prompt asks the LLM to end on.
# Used by `_has_transitional_close` to verify the LLM complied.
_TRANSITION_PHRASES: tuple[str, ...] = (
    "anyway",
    "back to it",
    "moving on",
    "where were we",
    "alright back",
    "okay back",
    "right back",
)


def _has_transitional_close(narration: str) -> bool:
    """Loose check: does the narration end with something that flows
    back into the show? Used only for telemetry — the LLM may use a
    variant not in this list (e.g. "...anyway."), so we soft-match
    and log, never reject."""
    tail = (narration or "").lower().strip()
    # Strip trailing punctuation from the tail for the match.
    tail = re.sub(r"[\.\!\?\,\;\:\—\-]+$", "", tail)
    return any(tail.endswith(p) for p in _TRANSITION_PHRASES)


def _trim_to_speech_cap(narration: str) -> str:
    """If the LLM overshoots the speech cap, drop trailing sentences
    until under. Same pattern episode_grounder uses for the 26s scene
    cap; for reactions we use a tighter 18s cap because they should
    feel like quick asides."""
    if estimate_speech_seconds(narration) <= _MAX_REACTION_SPEECH_SEC:
        return narration
    parts = re.split(r"(?<=[.!?])\s+", narration.strip())
    if not parts:
        return narration
    # Drop trailing sentences until under cap. Keep at least one.
    while len(parts) > 1 and estimate_speech_seconds(" ".join(parts)) > _MAX_REACTION_SPEECH_SEC:
        parts.pop()
    return " ".join(parts).strip()


async def author_chat_reaction(
    client,
    *,
    messages: tuple[str, ...],
    last_spoken_narration: str = "",
    next_queued_narration: str = "",
    current_repo_url: str = "",
    current_repo_about: str = "",
    show_memory: str = "",
) -> str | None:
    """Author a one-shot chat reaction. Returns the narration text or None.

    The LLM bridges from `last_spoken_narration` into `next_queued_narration`
    using `messages` as material. Returns None when:
      - The LLM returns the literal token NONE (chose to skip)
      - The LLM call raises (transport, quota, etc.)
      - The response can't be parsed as `{"narration": "..."}`
      - The parsed narration is empty after strip

    Otherwise returns the narration, hard-capped to ≤18s of speech.
    Never raises — the caller treats None as "no reaction this cycle".
    """
    if not messages:
        return None

    system = (
        _REACTION_SYSTEM_PROMPT_HEADER
        + "\n\n"
        + SHOW_VOICE
    )
    payload = _build_user_payload(
        messages=messages,
        last_spoken_narration=last_spoken_narration,
        next_queued_narration=next_queued_narration,
        current_repo_url=current_repo_url,
        current_repo_about=current_repo_about,
        show_memory=show_memory,
    )
    try:
        raw = await client.complete(
            system=system,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
    except Exception as e:  # noqa: BLE001 — reactor never raises to the worker
        logger.warning(
            "chat_reactor.author_call_failed error=%s msgs=%s",
            str(e)[:160], len(messages),
        )
        return None

    cleaned = (raw or "").strip()
    if not cleaned:
        logger.info("chat_reactor.author_returned_empty msgs=%s", len(messages))
        return None
    if cleaned.upper() == "NONE":
        logger.info("chat_reactor.author_skipped msgs=%s reason=none", len(messages))
        return None

    # Strip optional code fence the model sometimes emits despite the
    # instruction (defense in depth, same trick episode_author uses).
    if cleaned.startswith("```"):
        cleaned = cleaned.lstrip("`")
        # Drop the language hint line (e.g. "json\n") if present.
        if "\n" in cleaned:
            first, _, rest = cleaned.partition("\n")
            if first.strip().lower() in ("json", ""):
                cleaned = rest
        cleaned = cleaned.rstrip("`").strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        logger.warning(
            "chat_reactor.author_parse_failed error=%s raw=%r",
            str(e)[:80], cleaned[:160],
        )
        return None
    if not isinstance(data, dict):
        logger.warning(
            "chat_reactor.author_wrong_shape raw=%r", cleaned[:160],
        )
        return None
    narration = str(data.get("narration") or "").strip()
    if not narration:
        logger.info("chat_reactor.author_empty_narration msgs=%s", len(messages))
        return None

    # Hard cap. If the LLM overshoots the speech budget, we drop
    # trailing sentences here. This DOES risk truncating the
    # transitional close phrase — that's the trade-off vs. shipping a
    # 30-second monologue between scenes.
    final_narration = _trim_to_speech_cap(narration)
    has_close = _has_transitional_close(final_narration)
    logger.info(
        "chat_reactor.authored chars=%s est_speech_sec=%.2f has_transitional_close=%s msgs=%s",
        len(final_narration),
        estimate_speech_seconds(final_narration),
        has_close, len(messages),
    )
    if not has_close:
        # Soft warning — the LLM violated the prompt's transitional-close
        # requirement. Run will continue, but flag so we can spot a
        # regression in how reactions feel.
        logger.warning(
            "chat_reactor.no_transitional_close narration=%r",
            final_narration[:160],
        )
    return final_narration
