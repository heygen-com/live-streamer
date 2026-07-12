"""Clean narration plus timed browser-cue sidecar compilation."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .cues import BrowserCue, CuePayloadError, parse_payload

logger = logging.getLogger(__name__)


_CONTROL_MARKER_RE = re.compile(r"\[(SEG_START|SEG_END|VIEW|HIGHLIGHT|CUE)(?::|\])")
_VOICE_CONTROL_TAG_RE = re.compile(
    r"\[(?:"
    # Reactions (sound effects)
    r"laughs?(?:\s+harder)?|laughter|starts\s+laughing|chuckles?|giggles?|"
    r"wheezing|whispers?|whispering|sighs?|exhales?|breathes?|"
    r"coughs?|clears\s+throat|snorts?|gasps?|gulps?|scoffs?|yawns?|"
    # Delivery (prosody — original set)
    r"sarcastic|curious|excited|mischievously|deadpan|"
    r"exasperated|snarky|disappointed|surprised|serious|playful|"
    # 2026-05-28 (phase 3): expanded ElevenLabs v3 delivery palette.
    # Adding the full set the v3 docs publicly advertise (cheerfully,
    # flatly, hesitates, stammers, etc) + emotional states (excited
    # already in, plus nervous, frustrated, calm, sad, angry, happily,
    # sorrowful). All delivery tags are safe to strip — if the underlying
    # TTS doesn't recognize them they degrade to neutral; if it DOES,
    # we get free prosody. Pinned by test_voice_tags_advertised_in_show_voice_are_all_stripped.
    r"nervous|frustrated|calm|happily|angry|cheerfully|flatly|"
    r"hesitates|stammers|sad|sorrowful|"
    # Intensity (caps versions advertised in SHOW_VOICE — case-insensitive
    # match covers both [SHOUTING] and [shouting])
    r"shouting|"
    # Pacing
    r"(?:short\s+|long\s+)?pause"
    r")\]",
    re.IGNORECASE,
)

# 2026-06-04: [long pause] (~1-1.5s) reads as dead/awkward air on this show, so
# it's removed from the authoring palette (SHOW_VOICE / episode_author). This is
# the hard backstop: even if the model emits one from training, downgrade it to a
# normal [pause] (~0.5s) in the TTS-bound text. Applied before alignment-stripping
# so word_tracker offsets are unaffected (both pause forms strip to nothing).
_LONG_PAUSE_RE = re.compile(r"\[long\s+pause\]", re.IGNORECASE)
# 2.2, not the emitter's NOMINAL 2.5 (2026-06-03). Measured from real word
# timestamps across many runs, the avatar's ACTUAL all-in rate (articulation +
# the [pause]/[long pause] silence + ellipsis/em-dash micro-pauses this
# persona leans on) is ~2.19 w/s (median; range 1.97-2.67). The 2.5 nominal
# under-counts real duration by ~14%, and because the runway gate keys off this
# estimate, that bias COMPOUNDS into an ever-growing buffer (verified: HeyGen
# word-aligned ~113s ahead of the avatar, growing ~14% of elapsed). 2.2 is the
# measured median, so the estimate ~matches reality and the buffer stops
# ballooning. (The exact, per-content fix is to key runway off the real
# last_word.end vs player clock — a follow-up; this kills the systematic drift.)
DEFAULT_WORDS_PER_SECOND = 2.2
# Thresholds: 16.0s / 22.0s. The 9-run audit (2026-05-26) showed 78%
# of fallback rejections were speech-length: first attempts coming in
# around 22-23s got pulled to 16s on repair, undershoot the floor,
# fallback. Widening from 16.5/21.5 to 16.0/22.0 gives the repair
# 2026-05-26: ceiling raised 22→26. Live audit of the 09:55 run found
# safe_fallback firing on scenes that were 1-2s over the 22 cap (e.g.,
# 23.2s scene rejected, replaced with generic "Most repos do their best
# work below the hero" filler). The LLM consistently lands close to the
# cap because the persona-shaped beats (claim → quote → roast → repair
# note) want ~50-55 words. 26 gives breathing room. Post-push math
# stays in band: 55s push gate + 26s max = 81s, just under the 85s
# target_high. If you raise MAX further, also raise heygen_target_high_sec.
MIN_SEGMENT_SPEECH_SEC = 16.0
MAX_SEGMENT_SPEECH_SEC = 26.0


class SegmentPlanError(ValueError):
    """Raised when a planned segment is unsafe or cannot be compiled."""


@dataclass(frozen=True)
class SegmentCue:
    anchor: str
    cue: BrowserCue
    occurrence: int = 1

    def to_payload(self) -> dict[str, Any]:
        payload = self.cue.to_payload()
        payload["anchor"] = self.anchor
        payload["occurrence"] = self.occurrence
        return payload


@dataclass(frozen=True)
class SegmentPlan:
    title: str
    narration: str
    cues: tuple[SegmentCue, ...] = ()
    source: str | None = None

    @property
    def estimated_speech_sec(self) -> float:
        return estimate_speech_seconds(self.narration)


@dataclass(frozen=True)
class CompiledMarker:
    type: str
    char_offset: int
    payload: str | None

    def to_json_record(self) -> dict[str, Any]:
        return {"type": self.type, "char_offset": self.char_offset, "payload": self.payload}


@dataclass(frozen=True)
class CompiledSegment:
    title: str
    spoken_text: str
    markers: tuple[CompiledMarker, ...]
    estimated_speech_sec: float
    source: str | None = None
    alignment_text: str | None = None

    def markers_json(self) -> str:
        return json.dumps([marker.to_json_record() for marker in self.markers])

    @property
    def word_tracking_text(self) -> str:
        """Text coordinate space used by word timestamp alignment.

        `spoken_text` is what we send to the voice engine, including safe
        audio-control tags like `[sighs]`. Those tags may not appear as normal
        words in provider alignment events, so cue offsets are computed against
        this tag-free text instead.
        """
        return self.alignment_text if self.alignment_text is not None else self.spoken_text


def parse_segment_plan(raw: str) -> SegmentPlan:
    """Parse the strict JSON shape we want from the planner LLM."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SegmentPlanError(f"segment plan must be valid JSON: {e.msg}") from e
    if not isinstance(data, dict):
        raise SegmentPlanError("segment plan must be a JSON object")

    title = _required_string(data, "title")
    narration = _required_string(data, "narration")
    source = _optional_string(data, "source")
    raw_cues = data.get("cues", [])
    if not isinstance(raw_cues, list):
        raise SegmentPlanError("segment plan field 'cues' must be a list")

    cues: list[SegmentCue] = []
    for idx, item in enumerate(raw_cues):
        if not isinstance(item, dict):
            raise SegmentPlanError(f"cue #{idx + 1} must be a JSON object")
        cues.append(_parse_segment_cue(item, idx + 1))

    return SegmentPlan(title=title, narration=narration, cues=tuple(cues), source=source)


def compile_segment(
    plan: SegmentPlan,
    *,
    extra_known_slugs: Iterable[str] = (),
    drop_unresolved_cues: bool = False,
) -> CompiledSegment:
    if _CONTROL_MARKER_RE.search(plan.narration):
        raise SegmentPlanError("narration must not contain inline control markers")

    narration = _normalize_narration(plan.narration)
    # SPOKEN-form normalizer: strip URL-sounding "owner / repo" slug forms from
    # the narration the avatar speaks. KNOWN slugs (this plan's cue targets PLUS
    # any caller-supplied `extra_known_slugs` — the active episode repo + current
    # trending-map slugs) also catch the COMPACT form ("anthropics/skills") even
    # when no cue references it. Applied to the anchor below with the SAME
    # transform so cue char_offsets still resolve; cue TARGETS stay exact.
    known_slugs = set(slugs_from_cues(plan.cues))
    known_slugs.update(s for s in extra_known_slugs if s)
    narration = humanize_repo_slugs(narration, known_slugs)
    # Downgrade any [long pause] → [pause] before it reaches TTS (2026-06-04).
    narration = _LONG_PAUSE_RE.sub("[pause]", narration)
    alignment_text = strip_voice_control_tags(narration)
    estimated_speech_sec = estimate_speech_seconds(alignment_text)
    if estimated_speech_sec > MAX_SEGMENT_SPEECH_SEC:
        raise SegmentPlanError(
            f"segment is too long: {estimated_speech_sec:.2f}s exceeds {MAX_SEGMENT_SPEECH_SEC:.0f}s hard cap"
        )
    markers: list[CompiledMarker] = []
    for segment_cue in plan.cues:
        anchor = humanize_repo_slugs(segment_cue.anchor, known_slugs)
        try:
            offset = _find_anchor_offset(alignment_text, anchor, segment_cue.occurrence)
        except SegmentPlanError:
            if not drop_unresolved_cues:
                raise
            # A single cue whose anchor doesn't resolve in the tag-stripped,
            # slug-humanized alignment text must NOT take down the whole scene.
            # The grounder's _drop_stale_anchor_cues checks the RAW narration, so
            # an anchor slice that spans a [pause]/[sighs] tag passes there but
            # fails here (strip_voice_control_tags removed the tag). Drop just
            # this cue, keep the scene + its other cues. Opt-in so the reactive
            # planner's strict validation is unchanged.
            logger.info(
                "segment_plan.cue_anchor_unresolved_dropped anchor=%r op=%s target=%r",
                segment_cue.anchor[:60],
                segment_cue.cue.op,
                (segment_cue.cue.target or "")[:60],
            )
            continue
        markers.append(
            CompiledMarker(
                type="CUE",
                char_offset=offset,
                payload=json.dumps(segment_cue.cue.to_payload(), sort_keys=True),
            )
        )

    return CompiledSegment(
        title=plan.title.strip(),
        spoken_text=narration,
        markers=tuple(sorted(markers, key=lambda marker: marker.char_offset)),
        estimated_speech_sec=estimated_speech_sec,
        source=plan.source,
        alignment_text=alignment_text,
    )


def estimate_speech_seconds(
    text: str,
    *,
    words_per_second: float = DEFAULT_WORDS_PER_SECOND,
    words_per_minute: float | None = None,
) -> float:
    words = re.findall(r"\b[\w'-]+\b", text)
    if not words:
        return 0.0
    if words_per_minute is not None:
        words_per_second = words_per_minute / 60.0
    return round(len(words) / words_per_second, 2)


def _parse_segment_cue(data: dict[str, Any], index: int) -> SegmentCue:
    anchor = _required_string(data, "anchor")
    occurrence = data.get("occurrence", 1)
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 1:
        raise SegmentPlanError(f"cue #{index} field 'occurrence' must be a positive integer")

    cue_payload = {
        key: data[key]
        for key in ("op", "target", "value", "lead_ms")
        if key in data
    }
    try:
        cue = parse_payload(json.dumps(cue_payload))
    except CuePayloadError as e:
        raise SegmentPlanError(f"cue #{index} is invalid: {e}") from e
    return SegmentCue(anchor=anchor, cue=cue, occurrence=occurrence)


def _find_anchor_offset(text: str, anchor: str, occurrence: int) -> int:
    anchor = anchor.strip()
    if not anchor:
        raise SegmentPlanError("cue anchor must be non-empty")

    text_lower = text.lower()
    anchor_lower = anchor.lower()
    start = 0
    for _ in range(occurrence):
        idx = text_lower.find(anchor_lower, start)
        if idx < 0:
            raise SegmentPlanError(f"cue anchor not found in narration: {anchor!r}")
        start = idx + len(anchor_lower)
    return idx


def _normalize_narration(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


# Owner/repo SPOKEN-form normalizer (2026-05-31). The episode/transition LLMs
# keep speaking GitHub slug forms verbatim — "anthropics / skills",
# "cursor / plugins", "codecrafters-io / build-your-own-x" — which sound like a
# URL being read aloud on stream. The prompt is the primary fix; this is a
# deterministic safety net that catches leaks.
#
# PRECISION: we only rewrite the SPACED slash form ("owner / repo", whitespace
# on BOTH sides of the slash), which is exactly how the model emits slugs in
# prose. Normal English idioms write the slash WITHOUT surrounding spaces
# ("and/or", "TCP/IP", "read/write", "24/7"), so they are left untouched.
#
# OFFSET-SAFETY: compile_segment applies this to the spoken narration AND to
# each cue's ANCHOR with the SAME transform before computing char_offsets, so
# anchors still resolve. Cue TARGETS (on-page GitHub text the cursor points at)
# are NEVER touched — grounding keeps exact slugs.
# Generic catch-all: only the SPACED slash form, which English idioms don't use.
_REPO_SLUG_SPACED_RE = re.compile(
    r"(?<![\w./])([A-Za-z0-9][\w.-]+)\s+/\s+([A-Za-z0-9][\w.-]+)(?![\w/])"
)
# Extract owner/repo slugs from cue target/value strings (incl. href selectors
# like css=a[href$="/owner/repo"]). Owner excludes dots so "github.com/trending"
# is not mistaken for a slug; the lookbehind allows a leading "/" (href paths)
# but rejects a preceding letter/digit/dot.
_SLUG_IN_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9.])([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9][\w.-]+)"
)


def _humanize_repo(repo: str) -> str:
    """'build-your-own-x' -> 'build your own x'; 'skills' -> 'skills'."""
    humanized = re.sub(r"[-_]+", " ", repo).strip()
    return re.sub(r"\s+", " ", humanized)


def _humanize_repo_slug_match(match: "re.Match[str]") -> str:
    """Replace a spoken 'owner / repo' slug with the humanized repo name.

    Drops the owner (the recognizable part is the repo) and turns separators
    into spaces: 'codecrafters-io / build-your-own-x' -> 'build your own x'. The
    prompt produces the richer owner-aware forms ("Anthropic's Skills repo");
    this only has to stop the URL-sounding slash from being spoken."""
    return _humanize_repo(match.group(2)) or match.group(0)


def slugs_from_cues(cues) -> "frozenset[str]":
    """Owner/repo slugs referenced by a plan's cue targets/values — the
    KNOWN-repo set used to humanize COMPACT slugs ("anthropics/skills") in
    spoken narration. Cue grounding already carries exact GitHub slugs in its
    targets, so this is the safe, context-driven signal the operator asked for
    (vs. a blind compact-slash regex that would also eat 'read/write')."""
    slugs: set[str] = set()
    for sc in cues:
        cue = getattr(sc, "cue", None)
        for field in (getattr(cue, "target", None), getattr(cue, "value", None)):
            if not field:
                continue
            for m in _SLUG_IN_TEXT_RE.finditer(str(field)):
                slugs.add(f"{m.group(1)}/{m.group(2)}")
    return frozenset(slugs)


def humanize_repo_slugs(value: str, known_slugs: "Iterable[str]" = ()) -> str:
    """Rewrite spoken owner/repo slug forms to natural names. Idempotent.

    Two passes:
      1) KNOWN slugs (from cue targets / current / trending) — rewritten in
         BOTH compact ('anthropics/skills') and spaced ('anthropics / skills')
         forms. URL-safe: a slug preceded by '/' or '.' (i.e. inside a URL) is
         left alone.
      2) Generic SPACED form — any remaining 'owner / repo' the model spoke
         like a URL. Compact unknown slashes ('read/write', 'and/or') are NOT
         touched, exactly because they could be ordinary English."""
    if not value:
        return value
    for slug in known_slugs:
        slug = (slug or "").strip()
        if "/" not in slug:
            continue
        owner, _, repo = slug.partition("/")
        if not owner or not repo:
            continue
        pat = re.compile(
            r"(?<![\w/.])" + re.escape(owner) + r"\s*/\s*" + re.escape(repo) + r"(?![\w/])",
            re.IGNORECASE,
        )
        value = pat.sub(_humanize_repo(repo) or slug, value)
    return _REPO_SLUG_SPACED_RE.sub(_humanize_repo_slug_match, value)


def strip_voice_control_tags(value: str) -> str:
    """Remove provider audio-control tags from alignment text.

    ElevenLabs-style bracket tags can shape delivery while not necessarily
    producing a timestamped spoken word. Keep them in `spoken_text` for TTS,
    but remove them from the coordinate space used by cue anchors.
    """
    without_tags = _VOICE_CONTROL_TAG_RE.sub(" ", value)
    return _normalize_narration(without_tags)


def _required_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SegmentPlanError(f"segment plan requires non-empty string field '{key}'")
    return value.strip()


def _optional_string(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SegmentPlanError(f"segment plan field '{key}' must be a string when present")
    value = value.strip()
    return value or None
