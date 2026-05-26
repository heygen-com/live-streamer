import json

import pytest

from showrunner.segment_plan import (
    DEFAULT_WORDS_PER_SECOND,
    MAX_SEGMENT_SPEECH_SEC,
    SegmentPlanError,
    SegmentPlan,
    compile_segment,
    estimate_speech_seconds,
    parse_segment_plan,
    strip_voice_control_tags,
)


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


def test_strip_voice_control_tags_leaves_unknown_brackets_alone():
    assert strip_voice_control_tags("Look at [beta] builds. [curious] Weird.") == "Look at [beta] builds. Weird."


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
