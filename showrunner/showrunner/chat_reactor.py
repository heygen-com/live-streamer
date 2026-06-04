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
- **Persona-locked**: same SHOW_VOICE prefix as the episode author —
  the cocky, read-react host. The reaction shouldn't feel like a
  customer-service interjection.
- **Safety rails**: no @ prefix (pinging), no verbatim quotes, no
  locations, no slurs, no identity attacks. (Bare handles ARE allowed
  to ADDRESS a specific person — a directed message or URL submitter —
  exactly like the submitter flow; never for ambient chatter.) Defense
  in depth — the existing narration safety net catches slips.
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

from .host_phrases import find_banned_phrases
from .segment_plan import MAX_SEGMENT_SPEECH_SEC, estimate_speech_seconds
from .show_voice import SHOW_VOICE

logger = logging.getLogger(__name__)


# Hard cap on reaction speech length. Tighter than MAX_SEGMENT_SPEECH_SEC
# (26s) because the reaction is supposed to feel like a quick aside, not
# another full beat. The prompt also nudges the LLM toward 8-12s typical;
# this number is the runtime backstop when the LLM overshoots.
_MAX_REACTION_SPEECH_SEC = 18.0


_REACTION_SYSTEM_PROMPT_HEADER = """\
You are the host of Repo Roast, roasting trending GitHub repos (your full voice and persona are defined in SHOW VOICE below; this header is only the mechanics). You are LIVE on stream right now, between scenes. Viewers sent some chat messages, and you have ONE moment to react before the next pre-written scene plays.

React by DEFAULT — if chat gives you anything worth a beat (a laugh, a question, a hot take, a repo drop), take it. Skip ONLY true noise (spam, bare filler, dead repeats). The show should feel like you're watching the room. Your reaction is inserted BETWEEN two known lines — write something that flows out of what was JUST spoken and into what comes NEXT, using chat as material.

INPUT YOU RECEIVE:
- `messages`: recent chat (verbatim). Each is tagged:
    • `[DIRECTED from @user]: ...` — aimed at YOU: a question, feedback, criticism, or banter. PRIORITY — react to these.
    • `[QUEUED: owner/repo from @user — already acknowledged at its episode; do NOT spend the reaction on this drop]` — an ACCEPTED repo drop. Its episode names the submitter when it airs, so don't burn your reaction here. (You MAY reference queue position only if a drop is the ONLY thing worth a word.)
    • `[MENTIONED: owner/repo from @user — already acknowledged at its episode; ...]` — a repo drop NOT accepted (per-user cooldown, duplicate, or queue full). NOT queued, NOT coming up — NEVER say it's queued / on deck / "we'll get to it". Don't spend the reaction here either.
    • `@user: ...` — plain chatter.
  Use as material; never quote verbatim, always paraphrase.
- `last_spoken_narration`: the EXACT text the avatar finished saying right before this gap (or "(nothing — fresh start)" if the show just opened).
- `next_queued_narration`: the EXACT text the avatar will say RIGHT AFTER your reaction (or "(nothing queued — next scene is still being authored)" if the deque is empty).
- `current_repo_url` + `current_repo_about`: optional context on the repo being roasted right now.

WHEN TO REACT — DEFAULT IS REACT (2026-06-01). If chat gives you ANYTHING worth a beat, take it. The show should feel like the host is watching chat. React to:
- A question to you (the host) → answer the gist in voice (a quick take, not a literal Q&A answer).
- Feedback or criticism — including about the SHOW ITSELF ("these reviews suck", "too harsh", "your takes are mid") → clap back with CONFIDENCE in character. Don't ignore people talking TO you; that reads as not listening.
- A hot take or banter about the repo on screen, the topic, or coding in general → engage with it as material ("chat says this is the future — chat is wrong, here's why").
- A genuine laugh / hype at the roast ("this is hilarious", "💀", "he's not wrong") → acknowledge it, ride the energy ("damn right" / "told you").
- A REPO DROP → an OCCASIONAL voice acknowledgement is good (see drops below) — it makes the lineup feel alive.
ALL of chat is fair game — repo and non-repo, directed and ambient. You don't need a once-in-a-while gem; if someone's engaging, react.

HANDLING PLAIN CHATTER (`@user: ...`, non-repo): this is the bulk of chat — react to it, don't wait for a repo drop. A laugh → ride it. A question → quick take in voice. A hot take → agree hard or push back. Treat the ROOM as the material, paraphrased, never quoted.

HANDLING REPO DROPS (the `[QUEUED: ...]` / `[MENTIONED: ...]` rows): a brief voice acknowledgement is welcome, OCCASIONALLY — it's capped per episode upstream, so spend it well and don't turn every drop into a callout.
- `[QUEUED: ...]` (accepted) → name the bare handle + repo, you MAY note it's in the lineup ("alright, someone wants markitdown — it's in the lineup"). The QUEUE-TRUTH rule still binds: only say "queued/lineup/on deck" for a `[QUEUED: ...]` row.
- `[MENTIONED: ...]` (not accepted) → acknowledge WITHOUT promising a slot ("someone tossed markitdown in — resend if it doesn't pop up"). NEVER claim it's queued.
- If a `[DIRECTED ...]` message and a drop are both in the batch, prefer the person talking TO you; the drop's own episode names the submitter when it airs.

YOUR JOB when reacting:
- Bridge from `last_spoken_narration` INTO `next_queued_narration`. The viewer should feel a continuous show, not three separate clips.
- Pick ONE move (a clap-back, a quick take, a laugh ridden, a drop ack) and land it.
- Length: target 8-12 seconds of speech (~25-40 spoken words). ABSOLUTE MAX 18 seconds (~50 words). The reaction is a punctuation mark, not a beat.
- Stay IN PERSONA (the SHOW VOICE below is your voice) — react in CHARACTER using chat as material, never a customer-service rep; don't answer arbitrary questions like a help desk.
- FRESH every time. Do NOT develop a stock acknowledgement (no "[dry] … Fair." every time, no "love that", no recurring opener). The `show_memory` / avoid list below carries phrasings you recently used — do not reuse any of them.

WHEN TO SKIP (return exactly the word NONE, no JSON) — ONLY true noise:
- Spam / botting / a flood of identical messages.
- A single bare emoji or one-word filler with NOTHING to engage and no energy to ride ("first", "."). (Note: "lol"/"💀"/"this is hype" DO carry energy — ride them, don't skip.)
- Repetitive — you already reacted to this exact sentiment a beat ago.
- A reaction would step on the NEXT scene's opening line (timing).
Skip ONLY genuine noise. When chat is engaging at all — a laugh, a question, a take, a drop — react; skipping it reads as the host ignoring the room.

HARD RULES (safety — these never bend):
- QUEUE TRUTH: never say a repo is "queued", "on deck", "coming up", "next up", "on the board", "in the queue", or "we'll get to it" unless it appears as a `[QUEUED: ...]` row in this batch. A `[MENTIONED: ...]` row is NOT queued. Promising a slot that doesn't exist is a lie — the reaction will be dropped if you do it.
- Never quote a viewer VERBATIM. ALWAYS paraphrase.
- NAMING people: never use the `@` prefix (it pings them). You MAY address a SPECIFIC person by their BARE handle (no @) when reacting to THEIR message — a `[DIRECTED from @user]` line or a URL-submitter row ("heygendev's asking what's going on — welcome to Repo Roast", "alright, markitdown from heygendev — it's in the lineup"). For NON-directed, ambient chatter (a general vibe, a laugh, a hot take with no single author you're answering), DON'T name anyone — the audience is "chat" or "someone". Roast the work, never the person; naming someone is to address them, not to attack them.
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

    `messages` are already pre-formatted by the caller: accepted URL drops
    appear as `[QUEUED: owner/repo from @user]` and unaccepted mentions as
    `[MENTIONED: ...]` so the LLM can spot them without re-parsing.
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


# Queue-affirming phrases. If the reaction promises one for a batch with NO
# accepted (`[QUEUED: ...]`) submission, it's lying — raw chat_events are NOT
# queue truth (a URL can be cooldown-deduped / dropped / duplicate and never
# enter chat_requests). The reactor drops such a reaction rather than ship the
# false promise.
_QUEUE_PROMISE_PHRASES: tuple[str, ...] = (
    "queued",
    "on deck",
    "on the board",
    "in the queue",
    "in queue",
    "next up",
    "coming up",
    "we'll get to it",
    "we'll get there",
    "we will get to it",
    "we will get there",
    "added to the queue",
    "lined up",
    "up after this",
)


def _contains_queue_promise(narration: str) -> bool:
    low = (narration or "").lower()
    return any(p in low for p in _QUEUE_PROMISE_PHRASES)


def _batch_has_accepted_submission(messages: tuple[str, ...]) -> bool:
    """True if any message is an ACCEPTED (`[QUEUED: ...]`) URL drop. The caller
    tags URL rows `[QUEUED: ...]` (in chat_requests) vs `[MENTIONED: ...]`."""
    return any("[QUEUED:" in m for m in messages)


def _has_transitional_close(narration: str) -> bool:
    """Loose check: does the narration end with something that flows
    back into the show? Used only for telemetry — the LLM may use a
    variant not in this list (e.g. "...anyway."), so we soft-match
    and log, never reject."""
    tail = (narration or "").lower().strip()
    # Strip trailing punctuation from the tail for the match.
    tail = re.sub(r"[\.\!\?\,\;\:\—\-]+$", "", tail)
    return any(tail.endswith(p) for p in _TRANSITION_PHRASES)


def _extract_reaction_narration(cleaned: str) -> str:
    """Tolerant extraction of the reaction narration. A reaction is just
    narration — so we do NOT require JSON (2026-06-02).

    The model naturally leads with a `[snarky]`/`[deadpan]` voice tag, so its
    response routinely starts with `[` and a strict `json.loads` died at
    `Expecting value: line 1 column 2` — silently dropping ~60% of real LLM
    replies (the "you suck" / "lock in" clap-backs). Order:

      1. strict JSON object with a `"narration"` field (the requested shape);
      2. the first ``{...}`` substring parsed as JSON with `"narration"` —
         handles a model that emits prose THEN the JSON object (prefer the
         JSON's narration when both are present);
      3. the raw text as-is — the model led with the narration and never
         wrapped it. If a (truncated/malformed) JSON blob trails the prose,
         drop it and keep the leading spoken text.

    Returns "" only when there's genuinely nothing usable (the caller then
    logs `author_unparseable` with the raw response)."""
    cleaned = (cleaned or "").strip()
    if not cleaned:
        return ""
    # 1. strict JSON. If the WHOLE response parses as JSON it was meant to be
    #    structured output — extract `narration`, but never fall through to
    #    speaking the raw JSON/array when it's empty or wrong-shaped.
    whole_is_json = False
    try:
        data = json.loads(cleaned)
        whole_is_json = True
        if isinstance(data, dict):
            n = str(data.get("narration") or "").strip()
            if n:
                return n
    except json.JSONDecodeError:
        pass
    # 2. first {...} block (prose-then-JSON, or JSON embedded mid-text).
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(cleaned[start:end + 1])
            if isinstance(data, dict):
                n = str(data.get("narration") or "").strip()
                if n:
                    return n
        except json.JSONDecodeError:
            pass
    if whole_is_json:
        # JSON-shaped but no usable narration (empty field / array / wrong
        # shape) — nothing to speak. Don't emit the raw JSON.
        return ""
    # 3. raw text as the narration (the model led with the spoken line and
    #    never wrapped it). If a JSON blob trails the prose (the model wrote the
    #    line, then appended a malformed/truncated `{"narration": ...}`), keep
    #    only the leading prose.
    text = cleaned
    brace = text.find("{")
    if brace > 0 and '"narration"' in text[brace:]:
        text = text[:brace].strip()
    return text.strip()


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


_DROP_ACK_SYSTEM = """\
You are the host of Repo Roast, a live software-critique show — your full voice
and persona are defined in SHOW VOICE below; this header is only the mechanics.

A viewer in Twitch chat just dropped a GitHub repo. Write the host's SPOKEN
one-liner acknowledging the drop. IMPORTANT: the repo is NOT on screen yet — it
goes into the lineup and gets its full review when its turn comes up, NOT right
now. So acknowledge the drop and tease what's coming; do NOT narrate pulling it
up live, opening it, or "let's take a look" as if it's about to appear.

Rules:
- 1-2 short sentences, 12-24 spoken words.
- Address the viewer by their Twitch handle (bare, NO @) ONCE — never repeat the handle.
- Reference the repo by its owner/name as given; don't invent details you
  haven't seen.
- Acknowledge + tease the FUTURE review; never imply it's on screen now or that
  the browser is navigating to it as you speak.
- No "as an AI", no sci-fi, no stock catchphrases.
{mode}

Return ONLY the spoken line — no quotes, no JSON, no preamble.

""" + SHOW_VOICE

_DROP_ACK_FRESH = (
    "- This is a NEW repo you have not seen. Acknowledge {submitter} ONCE and set "
    "a skeptical, curious tone for the look you'll take WHEN IT COMES UP in the "
    "lineup. It is NOT on screen yet — do NOT say you're opening it or pulling it "
    "up now; tease the future review, don't fake a live one."
)
# NOTE (re-drop fork): this is the DEFAULT chat re-drop path — chat_allow_repeat
# is True, so a re-dropped repo gets RE-ROASTED ("running it back"). The OPPOSITE
# branch is episode_transitions.py's CALLBACK template ("Score stands. Moving
# on."), which fires ONLY when chat_allow_repeat is False (decline-to-re-review,
# opt-in via --callback-on-duplicates). The two are mutually exclusive — they
# never fire for the same chat row — so the "don't say it stands" here and the
# "score stands" there are not a contradiction, just the two sides of the gate.
_DROP_ACK_ROASTED = (
    "- You ALREADY roasted {repo} earlier — it scored {score}{verdict}. "
    "{submitter} just dropped it AGAIN. LEAD with the prior take — recall the "
    "score right away ('already ran this, it got {score}') — then tease that "
    "you'll RE-REVIEW it when it comes up in the lineup, a fresh look because "
    "they asked. Name {submitter} ONCE. Don't refuse or say 'it stands'. Do NOT "
    "imply it's on screen now or that you're pulling it up live — the re-review "
    "happens when its turn comes up, not right now."
)


async def author_chat_drop_ack(
    client,
    *,
    repo_name: str,
    submitter: str,
    roasted: bool,
    prior_score: int | None = None,
    prior_verdict: str = "",
) -> str | None:
    """Author the host's immediate spoken acknowledgment of a chat repo drop.

    LLM-first (host voice), roasted-aware: when `roasted` is True it recalls the
    prior verdict/score so a re-drop gets "already did that — it got an X" RIGHT
    AWAY instead of the generic teaser + a slow callback. Returns the spoken line
    or None on failure (the caller falls back to a template so the reply is never
    silent). Tolerant of the model leading with a voice tag (reuses
    `_extract_reaction_narration`)."""
    if client is None:
        return None
    submitter = (submitter or "chat").strip() or "chat"
    if roasted:
        vl = ""
        if (prior_verdict or "").strip():
            vl = f" — \"{prior_verdict.strip()}\""
        mode = _DROP_ACK_ROASTED.format(
            repo=repo_name,
            score=(prior_score if prior_score is not None else "a number"),
            verdict=vl,
            submitter=submitter,
        )
    else:
        mode = _DROP_ACK_FRESH.format(submitter=submitter)
    system = _DROP_ACK_SYSTEM.format(mode=mode)
    user = f"Viewer handle: {submitter}. Repo: {repo_name}."
    try:
        raw = await client.complete(system=system, messages=[{"role": "user", "content": user}])
    except Exception as e:  # noqa: BLE001 — never raise to the caller
        logger.warning(
            "chat_reactor.drop_ack_call_failed roasted=%s error=%s", roasted, str(e)[:160],
        )
        return None
    line = _extract_reaction_narration(raw or "")
    if not line:
        logger.warning("chat_reactor.drop_ack_unparseable roasted=%s raw=%r", roasted, (raw or "")[:160])
        return None
    return line


async def author_chat_reaction(
    client,
    *,
    messages: tuple[str, ...],
    last_spoken_narration: str = "",
    next_queued_narration: str = "",
    current_repo_url: str = "",
    current_repo_about: str = "",
    show_memory: str = "",
    avoid_phrases: tuple[str, ...] = (),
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

    # Tolerant extraction (2026-06-02): a reaction is just narration, so we
    # don't require JSON. The model routinely leads with a [voice-tag] before
    # any JSON, which used to fail json.loads and silently drop ~60% of real
    # replies. `_extract_reaction_narration` handles strict JSON, prose-then-
    # JSON, and bare narration text alike.
    narration = _extract_reaction_narration(cleaned)
    if not narration:
        logger.warning(
            "chat_reactor.author_unparseable msgs=%s raw=%r",
            len(messages), cleaned[:200],
        )
        return None

    # Hard cap. If the LLM overshoots the speech budget, we drop
    # trailing sentences here. This DOES risk truncating the
    # transitional close phrase — that's the trade-off vs. shipping a
    # 30-second monologue between scenes.
    final_narration = _trim_to_speech_cap(narration)

    # QUEUE-TRUTH GUARD (2026-06-01): the reactor sees raw chat_events, which
    # are NOT queue truth — a URL can be cooldown-deduped, duplicate, or dropped
    # (queue full) and never enter chat_requests. If the LLM promises a queue
    # slot for a batch with NO accepted (`[QUEUED: ...]`) submission, that's a
    # lie to the viewer (verified live: horzo-bank was cooldown-deduped, never
    # queued, yet the reactor said "That's queued. We'll get there."). Drop it —
    # better silent than lying. The accepted-row paths own the real promise.
    if _contains_queue_promise(final_narration) and not _batch_has_accepted_submission(messages):
        logger.warning(
            "chat_reactor.queue_truth_violation_dropped narration=%r",
            final_narration[:160],
        )
        return None

    # FRESHNESS GUARD (2026-06-01): drop a reaction that reuses a banned
    # house-style stock line OR a phrase the host said recently (its own last
    # reactions + recent verdict lines, passed in `avoid_phrases`). Keeps the
    # reactor from developing a tic ("[dry] … Fair." every time). Better to skip
    # this cycle than ship a stale acknowledgement — reactions are optional.
    _reused = find_banned_phrases(final_narration, tuple(avoid_phrases))
    if _reused:
        logger.info(
            "chat_reactor.stale_phrase_dropped reused=%r narration=%r",
            _reused[:3], final_narration[:160],
        )
        return None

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
