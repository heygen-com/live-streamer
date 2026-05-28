"""Deterministic grounding: an EpisodePlan + one EvidenceBundle -> list[SegmentPlan].

No browser, no LLM. Each CueIntent becomes a cursor cue with a verified,
unique, live-resolving target — preferring a captured selector from the
bundle outline (css=#id / css=a[href], unique by construction), falling
back to a shortest-unique text= span, degrading to the section heading,
then skipping. `section` intents become scroll_to_anchor(target=id,
value=selector). Cues fire in narration order (= page order). Each scene
is validated with compile_segment (trim + drop-stale-anchor) and the
director's narration-safety net.
"""

from __future__ import annotations

import logging
import re

from .browser_director import _reject_unsafe_narration
from .browser_director import BrowserSceneError
from .cues import BrowserCue
from .episode_author import CueIntent, EpisodePlan, Scene
from .episode_capture import EvidenceBundle, OutlineEntry
from .segment_plan import (
    MAX_SEGMENT_SPEECH_SEC,
    SegmentCue,
    SegmentPlan,
    SegmentPlanError,
    compile_segment,
    estimate_speech_seconds,
)

logger = logging.getLogger(__name__)

_MAX_TARGET_WORDS = 12


def _count_overlapping(haystack: str, needle: str) -> int:
    count = 0
    start = 0
    while True:
        pos = haystack.find(needle, start)
        if pos == -1:
            break
        count += 1
        start = pos + 1
    return count


def _shortest_unique_span(text: str, context: str, *, max_words: int = _MAX_TARGET_WORDS) -> str | None:
    """Shortest substring of `context` that starts at `text`, is <= max_words,
    and occurs exactly once. None if no such span exists. (The executor matches
    text= by first occurrence, so a non-unique span lands on the wrong element.)"""
    low_ctx = context.lower()
    low_text = text.strip().lower()
    if not low_text:
        return None
    start = low_ctx.find(low_text)
    if start < 0:
        return None
    if _count_overlapping(low_ctx, low_text) == 1 and len(low_text.split()) <= max_words:
        return context[start:start + len(low_text)]
    tail = context[start:]
    words = tail.split()
    for n in range(len(low_text.split()), min(max_words, len(words) - 1) + 1):
        span = " ".join(words[:n])
        if _count_overlapping(low_ctx, span.lower()) == 1:
            return span
    return None


def _pick_anchor(intent: CueIntent, narration: str) -> str | None:
    """The narration phrase the cue fires on. Must be a substring of the
    narration (compile_segment requires it)."""
    low = narration.lower()
    if intent.anchor and intent.anchor.lower() in low:
        return intent.anchor
    if intent.text and intent.text.lower() in low:
        return intent.text
    return None


def _outline_entry_for(text: str, bundle: EvidenceBundle) -> OutlineEntry | None:
    """Best outline match for an intent's text: exact (case-insensitive) first,
    then containment."""
    low = text.strip().lower()
    if not low:
        return None
    for e in bundle.outline:
        if e.text.strip().lower() == low:
            return e
    for e in bundle.outline:
        if low in e.text.strip().lower() or e.text.strip().lower() in low:
            return e
    return None


def _anchor_by_id_or_label(key: str | None, bundle: EvidenceBundle):
    """Resolve a RepoAnchor by id, then by case-insensitive label."""
    if not key:
        return None
    for a in bundle.anchors:
        if a.id == key:
            return a
    low = key.strip().lower()
    for a in bundle.anchors:
        if a.label and a.label.strip().lower() == low:
            return a
    # also allow a section_id of the css=#id form to match an anchor's selector
    for a in bundle.anchors:
        if a.selector and a.selector == key:
            return a
    return None


def _section_cue(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """`section` intent -> scroll_to_anchor(target=id, value=selector). Landmine #2.

    Prefer the captured OUTLINE heading: its `css=#id` is resolved from GitHub's
    sibling anchor and verified robust against the live DOM. The scout's
    RepoAnchor reads the <h2>'s own id, which is EMPTY on current GitHub, so it
    falls back to a weak `text=` selector — use it only when the outline has no
    matching heading."""
    entry = _outline_entry_for(intent.text, bundle)
    if entry is not None and entry.kind == "heading" and entry.selector.startswith("css="):
        return SegmentCue(
            anchor=anchor_phrase,
            cue=BrowserCue(
                op="scroll_to_anchor",
                target=(entry.section_id or entry.selector),
                value=entry.selector,
            ),
        )
    a = _anchor_by_id_or_label(intent.text, bundle)
    if a is None:
        return None
    selector = (a.selector or "").strip()
    if not selector:
        logger.warning("episode.scroll_anchor_dropped", extra={"text": intent.text})
        return None
    return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op="scroll_to_anchor", target=a.id, value=selector))


def _degrade_to_section(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """Receipt won't ground uniquely -> point at the section heading it belongs
    to (a stable css=#id), so the cursor still lands somewhere meaningful."""
    entry = _outline_entry_for(intent.text, bundle)
    section_id = entry.section_id if entry is not None else None
    a = _anchor_by_id_or_label(section_id, bundle)
    if a is None or not (a.selector or "").strip():
        return None
    return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op="point", target=a.selector.strip()))


def _ground_intent(intent: CueIntent, *, narration: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """Map ONE CueIntent to a SegmentCue, or None (degrade chain exhausted)."""
    anchor_phrase = _pick_anchor(intent, narration)
    if anchor_phrase is None:
        return None

    if intent.kind == "section":
        return _section_cue(intent, anchor_phrase, bundle)

    op = "highlight" if intent.kind == "quote" else "point"

    # 1. Prefer a captured css= selector from the outline (unique by construction).
    entry = _outline_entry_for(intent.text, bundle)
    if entry is not None and entry.selector.startswith("css="):
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=entry.selector))

    # 2. Shortest-unique text= span from the README body.
    span = _shortest_unique_span(intent.text, bundle.readme_text)
    if span is not None:
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span}"))

    # 3. Degrade: point at the section heading the receipt belongs to.
    return _degrade_to_section(intent, anchor_phrase, bundle)


def _trim_narration_to_cap(narration: str) -> str:
    """Drop trailing sentences until under the speech cap (deterministic)."""
    parts = re.split(r"(?<=[.!?])\s+", narration.strip())
    while parts and estimate_speech_seconds(" ".join(parts)) > MAX_SEGMENT_SPEECH_SEC:
        parts.pop()
    return " ".join(parts).strip()


def _drop_stale_anchor_cues(narration: str, cues: tuple[SegmentCue, ...]) -> tuple[SegmentCue, ...]:
    low = narration.lower()
    return tuple(c for c in cues if c.anchor.lower() in low)


def _ground_scene(scene: Scene, bundle: EvidenceBundle) -> SegmentPlan | None:
    narration = scene.narration.strip()
    if not narration:
        return None

    # Narration safety net (reuse the director's banned-phrase guard).
    try:
        _reject_unsafe_narration(narration)
    except BrowserSceneError as e:
        logger.warning("episode.scene_unsafe", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None

    cues: list[SegmentCue] = []
    for intent in scene.cue_intents:
        gc = _ground_intent(intent, narration=narration, bundle=bundle)
        if gc is not None:
            cues.append(gc)

    # Trim to the cap, then drop any cue whose anchor fell off in the trim.
    if estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC:
        narration = _trim_narration_to_cap(narration)
    safe_cues = _drop_stale_anchor_cues(narration, tuple(cues))

    plan = SegmentPlan(
        title=scene.beat or "episode",
        narration=narration,
        cues=safe_cues,
        source="episode",
    )
    try:
        compile_segment(plan)
    except SegmentPlanError as e:
        logger.warning("episode.scene_rejected", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None
    return plan


def _y_of_cue(cue: SegmentCue, bundle: EvidenceBundle) -> float | None:
    """Best-effort vertical position of a cue's target, from the outline."""
    target = (cue.cue.value or cue.cue.target or "").strip()
    if not target:
        return None
    # scroll_to_anchor carries the selector in `value`; others in `target`.
    for e in bundle.outline:
        if e.selector and (e.selector == target or e.selector == cue.cue.target):
            return e.y_offset
        if target.startswith("text=") and e.text and e.text.lower() in target[len("text="):].lower():
            return e.y_offset
    return None


_BACKWARD_JUMP_LOG_THRESHOLD_PX = 200   # log any upward move beyond this
_BACKWARD_JUMP_DROP_THRESHOLD_PX = 800  # drop cues that jump THIS far back


def _log_backward_jumps(plan: SegmentPlan, bundle: EvidenceBundle) -> None:
    last_y: float | None = None
    for c in plan.cues:
        y = _y_of_cue(c, bundle)
        if y is None:
            continue
        if last_y is not None and y < last_y - _BACKWARD_JUMP_LOG_THRESHOLD_PX:
            logger.info(
                "episode.backward_jump",
                extra={"title": plan.title, "from_y": last_y, "to_y": y, "anchor": c.anchor},
            )
        last_y = y


def _filter_backward_jumps(
    plan: SegmentPlan, bundle: EvidenceBundle
) -> SegmentPlan:
    """Drop cues that jump more than `_BACKWARD_JUMP_DROP_THRESHOLD_PX`
    upward from the previous cue's vertical position.

    The README-top-to-bottom rule (operator feedback 2026-05-28): the
    camera should glide DOWN as the avatar talks, not bounce around. The
    author prompt asks for document order, but the LLM doesn't always
    comply. This filter is the deterministic enforcement: small backward
    drifts (e.g., pointing back at a recently-mentioned heading) are
    preserved (<800px), but cross-section jumps (e.g., from a code block
    in §examples back to the very top hero blurb) are dropped.

    Cues with unknown y (e.g., `wander`, or a target the outline doesn't
    map) pass through unchanged so non-spatial gestures aren't penalized.
    """
    kept: list[SegmentCue] = []
    dropped = 0
    last_y: float | None = None
    for c in plan.cues:
        y = _y_of_cue(c, bundle)
        if y is None:
            kept.append(c)
            continue
        if last_y is not None and y < last_y - _BACKWARD_JUMP_DROP_THRESHOLD_PX:
            dropped += 1
            logger.info(
                "episode.backward_jump_dropped",
                extra={
                    "title": plan.title,
                    "from_y": last_y,
                    "to_y": y,
                    "delta_px": last_y - y,
                    "anchor": c.anchor,
                    "op": c.cue.op,
                    "target": (c.cue.target or c.cue.value or "")[:80],
                },
            )
            continue
        kept.append(c)
        last_y = y
    if dropped == 0:
        return plan
    return SegmentPlan(
        title=plan.title,
        narration=plan.narration,
        cues=tuple(kept),
        source=plan.source,
    )


def _log_density(scene: Scene, plan: SegmentPlan) -> None:
    passive = sum(1 for c in plan.cues if c.cue.op in ("point", "highlight"))
    named = len(scene.cue_intents)
    if named >= 2 and passive < named - 1:
        logger.warning(
            "episode.under_grounded",
            extra={"title": plan.title, "named_receipts": named, "passive_cues": passive},
        )


def ground_episode(plan: EpisodePlan, bundle: EvidenceBundle) -> list[SegmentPlan]:
    """EpisodePlan -> ordinary SegmentPlans the reactive runtime consumes.

    The verdict (plan.verdict) travels separately with the EpisodePlan; the
    grounder only produces the scenes. Scenes that can't be grounded/compiled
    are skipped (the caller falls back to reactive if the result is empty)."""
    segments: list[SegmentPlan] = []
    for scene in plan.scenes:
        seg = _ground_scene(scene, bundle)
        if seg is None:
            continue
        # Enforce the README top-to-bottom traversal rule deterministically
        # (operator feedback 2026-05-28). The prompt asks for document
        # order, but the LLM doesn't always comply — drop cross-section
        # cross-page backward jumps before they reach the runtime.
        seg = _filter_backward_jumps(seg, bundle)
        _log_density(scene, seg)
        _log_backward_jumps(seg, bundle)
        # Per-scene cue targets — so a live run shows EXACTLY what each
        # episode scene will point/highlight/scroll at, to cross-reference
        # against the executor's fire-time logs when a cursor lands wrong.
        logger.info(
            "episode.scene_grounded title=%s cue_count=%s cue_targets=%s",
            seg.title,
            len(seg.cues),
            [f"{c.cue.op}:{(c.cue.target or c.cue.value or '')}" for c in seg.cues],
        )
        segments.append(seg)
    logger.info(
        "episode.grounded url=%s scenes_in=%s scenes_out=%s verdict_score=%s",
        bundle.repo_url, len(plan.scenes), len(segments), plan.verdict.score,
    )
    return segments
