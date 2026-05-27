"""Safe deterministic fallback for real browser scenes.

Mentor's accountability rule: when the primary planner fails, the
fallback must not become an invisible repetition hole. It rotates
through several pre-written variants, internally checks each candidate
against the same anti-repeat validator the planner uses, and only
emits the least-recently-used variant as an emergency last resort —
explicitly logged when that path fires.

Three properties:
- Same shape as before. Every variant returns a 2-shot scene with
  cue ops `[wait, scroll]`, durations and scroll size identical, so
  existing OBS/visual expectations don't change.
- The full anti-repeat check (`check_narration`) runs INSIDE this
  client against the variant candidates. Variants are picked in
  least-recently-used order; the first that passes the check is
  returned. If all variants fail, the absolute LRU variant is
  returned with a stderr log line so the operator (and an external
  observer) can see how often the emergency path fires.
- Caller (LLMScenePlanner) ALSO runs the validator on the compiled
  output. Defense in depth — if a variant slips past the internal
  check, the planner's outer check still catches it.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .anti_repeat import check_narration


logger = logging.getLogger(__name__)


# Pre-written variant corpus. Each entry is the two-shot narration that
# would be returned as the safe fallback. Wording deliberately differs
# scene-by-scene — same shape (slow / honest / scroll), different
# delivery — so a viewer who sees three fallbacks in a row hears three
# different paragraphs, not the same one three times.
#
# Mentor: "If fallback repeats, choose another fallback variant. Only
# if all fallback variants fail, allow the least-recently-used fallback
# as an emergency. We do not want fallback becoming an invisible
# repetition hole."
# v3d content-led variants: NO first-person UI mechanics. Each pair
# is (wait-shot, scroll-shot). Both shots read as generic stream-host
# observations about how repos earn or lose verdicts — anchored to
# what's OBSERVABLE on a README / file tree, not to what the host
# is about to do with the cursor. The cue (wait + scroll) fires
# silently underneath. Operator review (post the "you don't know how
# real humans talk" feedback): the prior variants were tutorial-
# narrator templates. These are commentator templates.
_VARIANTS: tuple[tuple[str, str], ...] = (
    (
        "Most repos do their best work below the hero. The install "
        "hides three scrolls down, between paragraphs of marketing copy nobody reads.",
        "First viewport is the pitch; the second is where the actual "
        "product appears. Everything that matters lives one scroll below the hero animation.",
    ),
    (
        "Pitch is the wrapping; the install is the gift. Three lines "
        "that copy-paste cleanly beat three paragraphs about why the philosophy matters.",
        "Substance arrives in the second viewport on a good repo, and "
        "never arrives at all on a bad one. The fold tells you which kind this is.",
    ),
    (
        "Repos earn the verdict in the first install command. A fresh "
        "clone reaching a working demo in under a minute earns trust fast.",
        "Anything else is the author writing essays instead of shipping "
        "receipts. The first command lives in the first viewport on a clean repo.",
    ),
    (
        "Honest tell on any repo: how many scrolls before the install "
        "command. Two or fewer, the author respects the reader's time.",
        "Six or more, the README is wearing a blazer over a tutu. The "
        "pitch lives at the top; the receipts come exactly one scroll below.",
    ),
    (
        "Good README opens with three lines: what this is, how to run "
        "it, what success actually looks like. The first viewport carries the whole audition.",
        "Bad README opens with badges, a hero image, and a sponsor "
        "button. The decoration says the author thought about the post, not the user.",
    ),
    (
        "Architecture lives in the file tree before any docs page "
        "explains it. A docs folder, an examples folder, a single config — clean signal.",
        "A flat root with twenty markdown files and no examples folder "
        "is the opposite signal. Structure is honesty made visible at the file-tree level.",
    ),
)


class ViewportSafeFallbackSceneClient:
    """Rotating, anti-repeat-aware safe fallback.

    State held across calls: an LRU clock for variant picks. Each
    `complete()` call advances the pointer and tries variants in
    least-recently-used order, validating each candidate against the
    recent spoken history extracted from the planner's user message.
    First passing variant wins. If all variants fail, the absolute
    LRU variant is emitted with an explicit emergency log.
    """

    def __init__(self) -> None:
        self._call_order = 0
        # Per-variant "last-used" tick. Higher = more recent. 0 means
        # never used. Picking the lowest non-emergency variant gives
        # LRU semantics without a deque.
        self._variant_last_used: list[int] = [0] * len(_VARIANTS)

    async def complete(self, *, system: str, messages: list[dict[str, Any]]) -> str:
        state = _extract_state(messages)
        page = state.get("current_page") if isinstance(state.get("current_page"), dict) else {}
        url = _string(page.get("url")) or "https://docs.github.com"
        title = _string(page.get("title")) or "current page"
        fallback_url = _string(state.get("fallback_url"))
        # Scout phase — different system prompt; return a URL choice,
        # not a scene plan. Validator does not apply here.
        if "You choose the next safe public page" in system:
            payload = {
                "url": url,
                "topic": f"safe fallback on {title[:60]}",
                "source_label": "safe_fallback",
            }
            if fallback_url:
                payload["fallback_url"] = fallback_url
            return json.dumps(payload)

        # Scene authoring path — pick a variant, check anti-repeat,
        # fall through to the next LRU candidate on reject.
        recent_spoken_texts = _list_of_strings(state.get("recent_spoken_texts"))
        used_phrases = tuple(_list_of_strings(state.get("used_phrases_recent")))
        variant_index, emergency = self._pick_variant(
            recent_spoken_texts=recent_spoken_texts,
            used_phrases=used_phrases,
        )
        narration_a, narration_b = _VARIANTS[variant_index]
        self._call_order += 1
        self._variant_last_used[variant_index] = self._call_order
        if emergency:
            logger.warning(
                "safe_fallback.emergency_lru_pick",
                extra={
                    "variant_index": variant_index,
                    "recent_count": len(recent_spoken_texts),
                    "url": url,
                },
            )

        payload = {
            "url": url,
            "topic": f"safe fallback on {title[:60]}",
            "source_label": "safe_fallback",
            "authored_shots": [
                {
                    "narration": narration_a,
                    "cue": {"op": "wander"},
                    "anchor": _safe_anchor(narration_a),
                },
                {
                    "narration": narration_b,
                    "cue": {"op": "scroll", "value": "down"},
                    "anchor": _safe_anchor(narration_b),
                },
            ],
        }
        if fallback_url:
            payload["fallback_url"] = fallback_url
        return json.dumps(payload)

    async def aclose(self) -> None:
        return None

    def _pick_variant(
        self,
        *,
        recent_spoken_texts: list[str],
        used_phrases: tuple[str, ...],
    ) -> tuple[int, bool]:
        """Return (variant_index, was_emergency).

        Iterates variants in LRU order (least-recently-used first), runs
        anti-repeat on each candidate's full two-shot text, returns the
        first that passes. If no variant passes, returns the absolute
        LRU variant with `was_emergency=True`.
        """
        # LRU order: index sorted ascending by last_used tick.
        order = sorted(range(len(_VARIANTS)), key=lambda i: self._variant_last_used[i])
        for idx in order:
            narration_a, narration_b = _VARIANTS[idx]
            candidate = f"{narration_a} {narration_b}"
            verdict = check_narration(
                candidate,
                recent_spoken_texts=recent_spoken_texts,
                used_phrases=used_phrases,
            )
            if verdict.ok:
                return idx, False
        # All variants rejected. Emit the absolute LRU variant; caller
        # logs the emergency.
        return order[0], True


def _list_of_strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()]


def _safe_anchor(narration: str) -> str:
    """Pick an anchor substring from the narration.

    The anchor must appear in the narration (case-insensitive) — the
    segment-plan compiler asserts this. Take the first 2-3 words.
    """
    words = narration.split()
    if len(words) >= 3:
        return " ".join(words[:3])
    return narration[:30]


def _extract_state(messages: list[dict[str, Any]]) -> dict[str, Any]:
    for message in reversed(messages):
        text = _message_text(message)
        start = text.find("{")
        if start < 0:
            continue
        try:
            parsed = json.loads(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            # The planner's user-turn JSON has a nested `show_state`
            # block; lift its `used_phrases_recent` so we can read it
            # at the top level. Same for `recent_spoken_texts` — when
            # the planner adds it to the payload (we do this below),
            # it lives at the top level already.
            show_state = parsed.get("show_state")
            if isinstance(show_state, dict):
                parsed.setdefault("used_phrases_recent", show_state.get("used_phrases_recent", []))
            return parsed
    return {}


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    pieces: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            pieces.append(block["text"])
    return "\n".join(pieces)


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
