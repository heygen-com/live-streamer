"""Tests that scout_handoff + safe_fallback variants compile in band
and follow the 'Commentator voice, not narrator voice' rule.

Operator feedback after the 2026-05-26 07:03 run: the old variants
were tutorial-narrator templates ('I am opening the next exhibit',
'moving the camera to the evidence', 'I am going to slow this down').
A real streamer comments on the CONTENT and lets the cursor follow.
This file pins the rule so future edits don't regress.
"""

from __future__ import annotations

import pytest

from showrunner.autonomous_loop import (
    _SCOUT_HANDOFF_VARIANTS,
    _build_scout_handoff_scene,
)
from showrunner.browser_director import PageSnapshot
from showrunner.llm_scene_planner import STABLE_SYSTEM_PROMPT
from showrunner.safe_fallback import _VARIANTS as _SAFE_FALLBACK_VARIANTS
from showrunner.segment_plan import (
    MAX_SEGMENT_SPEECH_SEC,
    MIN_SEGMENT_SPEECH_SEC,
    compile_segment,
)


# Phrases that are banned in scaffolding narration. If any variant
# starts using these the test will fail and force a rewrite.
_NARRATOR_VOICE_BANNED = [
    "let me click",
    "let me scroll",
    "let me read",
    "let me see",
    "let me check",
    "let me find",
    "i will read",
    "i will scroll",
    "i will click",
    "i'll click",
    "i'll scroll",
    "i'll read",
    "i'm going to",
    "i am going to",
    "moving the camera",
    "switching the camera",
    "switching tabs",
    "the page is about to load",
    "once it loads",
    "before it loads",
    "i am opening",
    "i am holding the verdict",
    "calling up",
    "pulling up the next",
    "loading the next one",
    "opening up the next page",
    "i have not seen this",
    "no take yet",
    "no verdict yet",
    "we are just moving",
    "we will see what shows up",
    "let's see what this is",
    "reading for the",
    "evidence first, then the talking",
    "going to scroll",
]


def _assert_no_narrator_voice(text: str, label: str) -> None:
    lowered = text.lower()
    hits = [phrase for phrase in _NARRATOR_VOICE_BANNED if phrase in lowered]
    assert not hits, (
        f"{label} contains banned narrator-voice phrases {hits!r}; rewrite as "
        f"commentator voice (observation about content, not mechanism)\n"
        f"Full text:\n{text}"
    )


# ─── Scout-handoff variants ─────────────────────────────────────────


@pytest.mark.parametrize("variant_index", range(len(_SCOUT_HANDOFF_VARIANTS)))
def test_scout_handoff_variant_uses_commentator_voice(variant_index: int) -> None:
    template, anchor = _SCOUT_HANDOFF_VARIANTS[variant_index]
    # Stress-test with the realistic topic span (3 → 9 words).
    for topic in (
        "Foo Bar repo",
        "Understand-Anything knowledge-graph tool",
        "docs/superpowers folder explaining what each subagent does and why",
    ):
        narration = template.format(topic=topic)
        _assert_no_narrator_voice(
            narration, f"scout_handoff V{variant_index} (topic={topic!r})"
        )


@pytest.mark.parametrize("variant_index", range(len(_SCOUT_HANDOFF_VARIANTS)))
def test_scout_handoff_variant_compiles_in_length_band(variant_index: int) -> None:
    """Every variant must compile cleanly within the relaxed
    16.0–22.0s gate across the REALISTIC topic-length range (3–9
    words). Scout's chosen topics in the live runs run 3–6 words on
    GitHub repos; the 9-word case is the stress ceiling. A variant
    that overshoots with a long topic falls through to safe_fallback
    and defeats the rotation."""
    for topic in (
        "Foo Bar repo",
        "Understand-Anything knowledge-graph tool",
        "docs/superpowers folder explaining what each subagent does and why",
    ):
        scene = _build_scout_handoff_scene(
            current_page=PageSnapshot(url="https://github.com/foo/bar"),
            target_url="https://github.com/foo/bar/tree/main/docs",
            topic=topic,
            fallback_url="https://docs.github.com",
            source_label="scout",
            raw_response="",
            variant_index=variant_index,
        )
        compiled = compile_segment(scene.plan)
        assert MIN_SEGMENT_SPEECH_SEC <= compiled.estimated_speech_sec <= MAX_SEGMENT_SPEECH_SEC, (
            f"scout_handoff V{variant_index} with topic={topic!r} "
            f"compiled to {compiled.estimated_speech_sec}s, outside "
            f"[{MIN_SEGMENT_SPEECH_SEC}, {MAX_SEGMENT_SPEECH_SEC}]"
        )


def test_scout_handoff_anchors_appear_in_their_narration() -> None:
    """Each variant's anchor must literally appear somewhere in its
    template; the navigate cue fires on this anchor at speech-time."""
    for i, (template, anchor) in enumerate(_SCOUT_HANDOFF_VARIANTS):
        sample = template.format(topic="sample topic")
        assert anchor.lower() in sample.lower(), (
            f"scout_handoff V{i} anchor {anchor!r} missing from narration"
        )


# ─── safe_fallback variants ─────────────────────────────────────────


@pytest.mark.parametrize("variant_index", range(len(_SAFE_FALLBACK_VARIANTS)))
def test_safe_fallback_variant_uses_commentator_voice(variant_index: int) -> None:
    shot1, shot2 = _SAFE_FALLBACK_VARIANTS[variant_index]
    _assert_no_narrator_voice(shot1, f"safe_fallback V{variant_index} shot 1")
    _assert_no_narrator_voice(shot2, f"safe_fallback V{variant_index} shot 2")


@pytest.mark.parametrize("variant_index", range(len(_SAFE_FALLBACK_VARIANTS)))
def test_safe_fallback_variant_total_in_length_band(variant_index: int) -> None:
    shot1, shot2 = _SAFE_FALLBACK_VARIANTS[variant_index]
    full = f"{shot1} {shot2}"
    words = len(full.split())
    est_sec = words / 2.5
    assert MIN_SEGMENT_SPEECH_SEC <= est_sec <= MAX_SEGMENT_SPEECH_SEC, (
        f"safe_fallback V{variant_index} concatenated narration is {est_sec:.2f}s "
        f"({words} words), outside [{MIN_SEGMENT_SPEECH_SEC}, {MAX_SEGMENT_SPEECH_SEC}]"
    )


# ─── System prompt: commentator-voice rule present ─────────────────


def test_stable_system_prompt_contains_commentator_voice_rule() -> None:
    """The 'Commentator voice, not narrator voice' section is the
    explicit HARD-rule block driving the LLM's voice. If it gets
    dropped or relocated, this test catches the regression."""
    assert "Commentator voice, not narrator voice" in STABLE_SYSTEM_PROMPT
    # A few of the explicitly banned openers must be enumerated in the
    # prompt so the LLM has concrete patterns to avoid.
    assert "let me click" in STABLE_SYSTEM_PROMPT.lower()
    assert "let me scroll" in STABLE_SYSTEM_PROMPT.lower()
    assert "moving the camera" in STABLE_SYSTEM_PROMPT.lower()
    # And at least one "RIGHT:" example so the prompt teaches the
    # replacement pattern, not just what to avoid.
    assert "RIGHT:" in STABLE_SYSTEM_PROMPT


def test_stacked_example_narrations_use_commentator_voice() -> None:
    """The example narrations inside the "Stacked combinations"
    section of the system prompt teach the LLM by imitation. If those
    examples themselves contain banned process-talk, the prompt is
    teaching the wrong thing. This test extracts every "narration"
    string in the F-block and asserts none contain the banned
    openers/verbs.

    Operator feedback after the first 3e draft: half of my own
    example narrations slipped into "Camera to it" / "Pulling up the
    docs" / "Dismissing it now" — exact phrases the same prompt
    BANS three sections above. Examples teach by imitation; bad
    examples + clear rules = the LLM picks whichever sounds easier.
    """
    import re
    if "F. Stacked combinations" not in STABLE_SYSTEM_PROMPT:
        pytest.skip("Stacked-combinations section not present (legacy prompt)")
    stacks_block = (
        STABLE_SYSTEM_PROMPT.split("F. Stacked combinations")[1]
        .split("G. Authoring")[0]
    )
    narrations = re.findall(r'"narration":\s*"([^"]+)"', stacks_block)
    assert len(narrations) >= 6, (
        f"expected at least 6 example narrations across the stacks; got {len(narrations)}"
    )
    for narration in narrations:
        _assert_no_narrator_voice(narration, f"stacked-combinations example")
