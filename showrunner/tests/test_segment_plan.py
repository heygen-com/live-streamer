import json

import pytest

from showrunner.segment_plan import (
    DEFAULT_WORDS_PER_SECOND,
    MAX_SEGMENT_SPEECH_SEC,
    SegmentPlanError,
    SegmentPlan,
    compile_segment,
    estimate_speech_seconds,
    humanize_repo_slugs,
    parse_segment_plan,
    strip_voice_control_tags,
)
from showrunner.cues import BrowserCue
from showrunner.segment_plan import SegmentCue


# ─── Issue 1 (2026-05-31): no spoken owner/repo slash forms in narration ─────


def test_humanize_repo_slugs_rewrites_spaced_slug_forms():
    assert humanize_repo_slugs("anthropics / skills is live") == "skills is live"
    assert humanize_repo_slugs("look at cursor / plugins now") == "look at plugins now"
    assert (
        humanize_repo_slugs("then codecrafters-io / build-your-own-x lands")
        == "then build your own x lands"
    )


def test_humanize_repo_slugs_leaves_english_slash_idioms_alone():
    # Normal idioms write the slash WITHOUT surrounding spaces — never touched
    # (no known-slug set, so the COMPACT form is left alone by design).
    for s in ("and/or", "TCP/IP", "read/write", "24/7", "input/output", "he/she"):
        assert humanize_repo_slugs(s) == s, s
    # A bare URL path is not the spaced slug form either.
    assert humanize_repo_slugs("github.com/trending") == "github.com/trending"


def test_humanize_repo_slugs_rewrites_compact_KNOWN_slugs_only():
    """Gap 1 (2026-05-31): compact 'owner/repo' (no spaces) is rewritten ONLY
    when it's a KNOWN slug (from cue targets / current / trending). Unknown
    compact slashes that could be English ('read/write') are left alone."""
    known = ("anthropics/skills", "cursor/plugins")
    assert humanize_repo_slugs("Anthropic pushed anthropics/skills today", known) == (
        "Anthropic pushed skills today"
    )
    assert humanize_repo_slugs("the cursor/plugins repo", known) == "the plugins repo"
    # Unknown compact slash is untouched even with a known set present.
    assert humanize_repo_slugs("a read/write split", known) == "a read/write split"
    # URL-embedded known slug is left intact (preceded by '/').
    assert (
        humanize_repo_slugs("see github.com/anthropics/skills", known)
        == "see github.com/anthropics/skills"
    )


def test_compile_segment_strips_compact_slug_via_extra_known_slugs_no_cue():
    """Belt-and-suspenders (2026-05-31): a compact slug with NO cue referencing
    it is still humanized when the caller passes it as an extra known slug
    (active episode repo / trending-map slugs)."""
    plan = SegmentPlan(
        title="claim",
        narration="Honestly anthropics/skills is just folders with a dream.",
        cues=(),  # no cue carries the slug
        source="episode",
    )
    # Without the hint, the compact form survives (we don't blind-regex compact).
    assert "anthropics/skills" in compile_segment(plan).spoken_text
    # With the active/trending slug supplied, it's humanized.
    compiled = compile_segment(plan, extra_known_slugs=("anthropics/skills",))
    assert "anthropics/skills" not in compiled.spoken_text
    assert "skills" in compiled.spoken_text


def test_compile_segment_strips_compact_slug_via_cue_target():
    """The compact slug in narration is humanized because the scene's own cue
    TARGET carries the exact slug (the known-slug signal), while that target
    stays exact for grounding."""
    plan = SegmentPlan(
        title="claim",
        narration="Anthropic quietly shipped anthropics/skills and I had to look.",
        cues=(
            SegmentCue(
                anchor="anthropics/skills",
                cue=BrowserCue(op="point", target='css=a[href$="/anthropics/skills"]'),
            ),
        ),
        source="episode",
    )
    compiled = compile_segment(plan)
    assert "anthropics/skills" not in compiled.spoken_text
    assert "skills" in compiled.spoken_text
    payload = json.loads(compiled.markers[0].payload)
    assert payload["target"] == 'css=a[href$="/anthropics/skills"]'  # exact, for grounding


def test_compile_segment_strips_spoken_slug_but_keeps_cue_target_exact():
    """The spoken text must not contain the slash slug, but the cue TARGET
    (on-page text the cursor points at) must keep the exact GitHub slug, and
    the cue must still resolve (offset found) because the anchor is normalized
    with the SAME transform as the narration."""
    plan = SegmentPlan(
        title="pick",
        narration="Anthropic quietly pushed anthropics / skills and I had to look.",
        cues=(
            SegmentCue(
                anchor="anthropics / skills",
                cue=BrowserCue(op="point", target="anthropics/skills"),
            ),
        ),
        source="episode",
    )
    compiled = compile_segment(plan)
    assert "anthropics / skills" not in compiled.spoken_text
    assert "skills" in compiled.spoken_text
    # The cue resolved (a marker was produced) and its TARGET keeps the slug.
    assert len(compiled.markers) == 1
    payload = json.loads(compiled.markers[0].payload)
    assert payload["target"] == "anthropics/skills"  # exact on-page text preserved


def test_parse_and_compile_segment_plan_to_sidecar_markers():
    plan = parse_segment_plan(
        json.dumps({
            "title": "Pricing scan",
            "narration": "I am opening the pricing page now. Watch the limits column.",
            "cues": [
                {"anchor": "opening the pricing page", "op": "click", "target": "Pricing nav", "lead_ms": -250},
                {"anchor": "limits column", "op": "highlight", "target": "Pricing limits column"},
            ],
        })
    )

    compiled = compile_segment(plan)

    assert compiled.spoken_text == "I am opening the pricing page now. Watch the limits column."
    assert [marker.type for marker in compiled.markers] == ["CUE", "CUE"]
    assert [marker.char_offset for marker in compiled.markers] == [
        compiled.spoken_text.index("opening the pricing page"),
        compiled.spoken_text.index("limits column"),
    ]
    payload = json.loads(compiled.markers[0].payload)
    assert payload == {"op": "click", "target": "Pricing nav", "lead_ms": -250}


def test_compile_rejects_inline_control_markers_in_narration():
    plan = parse_segment_plan(
        json.dumps({
            "title": "Bad plan",
            "narration": "Please say this [CUE: {\"op\":\"click\"}] out loud.",
            "cues": [],
        })
    )

    with pytest.raises(SegmentPlanError, match="inline control markers"):
        compile_segment(plan)


def test_compile_rejects_missing_anchor():
    plan = parse_segment_plan(
        json.dumps({
            "title": "Missing anchor",
            "narration": "Nothing to see here.",
            "cues": [{"anchor": "pricing", "op": "click", "target": "Pricing nav"}],
        })
    )

    with pytest.raises(SegmentPlanError, match="cue anchor not found"):
        compile_segment(plan)


def test_compile_supports_anchor_occurrence():
    plan = parse_segment_plan(
        json.dumps({
            "title": "Second mention",
            "narration": "Open pricing, then compare pricing again.",
            "cues": [{"anchor": "pricing", "occurrence": 2, "op": "highlight", "target": "Second pricing mention"}],
        })
    )

    compiled = compile_segment(plan)

    assert compiled.markers[0].char_offset == compiled.spoken_text.rindex("pricing")


def test_compile_keeps_voice_tags_for_tts_but_strips_them_for_alignment():
    plan = parse_segment_plan(
        json.dumps({
            "title": "Tagged",
            "narration": "Okay, [sighs] now we look at the pricing limits.",
            "cues": [{"anchor": "pricing limits", "op": "highlight", "target": "pricing limits"}],
        })
    )

    compiled = compile_segment(plan)

    assert compiled.spoken_text == "Okay, [sighs] now we look at the pricing limits."
    assert compiled.word_tracking_text == "Okay, now we look at the pricing limits."
    assert compiled.markers[0].char_offset == compiled.word_tracking_text.index("pricing limits")


def test_compile_downgrades_long_pause_to_pause_for_tts():
    """2026-06-04: [long pause] reads as awkward dead air, so it's removed from
    the palette AND hard-downgraded to [pause] at compile time even if the model
    emits one. The TTS-bound spoken_text must never carry a [long pause]; cursor
    alignment is unaffected (both pause forms strip out)."""
    plan = parse_segment_plan(
        json.dumps({
            "title": "Pause",
            "narration": "That's the whole repo. [long pause] Sure.",
            "cues": [],
        })
    )
    compiled = compile_segment(plan)
    assert "[long pause]" not in compiled.spoken_text.lower()
    assert "[pause]" in compiled.spoken_text
    assert compiled.word_tracking_text == "That's the whole repo. Sure."


def test_strip_voice_control_tags_leaves_unknown_brackets_alone():
    assert strip_voice_control_tags("Look at [beta] builds. [curious] Weird.") == "Look at [beta] builds. Weird."


def test_strip_voice_control_tags_handles_deadpan():
    """Pin the 2026-05-28 fix: [deadpan] was advertised in SHOW_VOICE but
    never stripped, so alignment_text still contained the literal tag and
    word_tracker mis-aligned cue offsets by ~9 characters per use."""
    assert strip_voice_control_tags("[deadpan] this is bad.") == "this is bad."
    assert strip_voice_control_tags("Okay, [DeadPan] now we look.") == "Okay, now we look."


def test_voice_tags_advertised_in_show_voice_are_all_stripped():
    """Pin the prompt-vs-regex contract: every audio tag SHOW_VOICE
    advertises MUST be stripped by _VOICE_CONTROL_TAG_RE.

    Without this test the lists drift (as they did with [deadpan] before
    2026-05-28). Drift is invisible until live: TTS plays the tag,
    word_tracker mis-aligns, cues fire on the wrong words.
    """
    import re as _re

    from showrunner.show_voice import SHOW_VOICE

    # Pull "[…]" from SHOW_VOICE that LOOKS like a tag (lowercase 1-2 word
    # form). Filters out SHAPE-guide examples like [State the claim].
    candidates = _re.findall(r"\[([a-z][a-z\s]{1,18})\]", SHOW_VOICE)
    advertised = {
        c.strip().lower()
        for c in candidates
        if _re.match(r"^[a-z]+(?:\s+[a-z]+)?$", c.strip().lower())
    }
    assert advertised, "SHOW_VOICE should advertise at least one tag"

    leaked: list[str] = []
    for tag in sorted(advertised):
        sample = f"hello [{tag}] world"
        stripped = strip_voice_control_tags(sample)
        if tag in stripped.lower():
            leaked.append(tag)

    assert not leaked, (
        f"SHOW_VOICE advertises {leaked} but _VOICE_CONTROL_TAG_RE in "
        f"segment_plan.py doesn't strip them. Add to the regex or stop "
        f"advertising them — they leak into alignment_text and misalign "
        f"the word_tracker."
    )


def test_parse_rejects_invalid_cue_payload():
    with pytest.raises(SegmentPlanError, match="unsupported cue op"):
        parse_segment_plan(
            json.dumps({
                "title": "Bad cue",
                "narration": "Open the page.",
                "cues": [{"anchor": "Open", "op": "purchase", "target": "checkout"}],
            })
        )


def test_estimate_speech_seconds_uses_word_count():
    assert estimate_speech_seconds("one two three", words_per_minute=180) == 1.0


def test_compile_rejects_segments_longer_than_hard_cap():
    words_needed = int(MAX_SEGMENT_SPEECH_SEC * DEFAULT_WORDS_PER_SECOND) + 10
    plan = SegmentPlan(title="Too long", narration=" ".join(["word"] * words_needed))

    with pytest.raises(SegmentPlanError, match="too long"):
        compile_segment(plan)
