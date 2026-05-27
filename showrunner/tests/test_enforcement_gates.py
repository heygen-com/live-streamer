"""Tests for the Phase 3b enforcement gates in `_build_valid_scene`.

Each gate is exercised in both directions (reject + pass) plus a
test that the rejection text matches what `_is_repairable_scene_error`
expects, so the one-repair flow engages on every gate.
"""

from __future__ import annotations

import re

import pytest

from showrunner.browser_director import (
    AuthoredShot,
    BrowserSceneRequest,
    PageSnapshot,
)
from showrunner.cues import BrowserCue
from showrunner.llm_scene_planner import (
    ScenePlannerError,
    _check_forbidden_beat_gate,
    _check_narration_action_mismatch_gate,
    _check_verdict_eligibility_gate,
    _check_visible_link_over_navigate_gate,
    _is_repairable_scene_error,
    _normalize_url,
    _urls_match,
)
from showrunner.segment_plan import SegmentCue, SegmentPlan
from showrunner.show_state import RepoRoastState


# ─── URL normalization helpers ────────────────────────────────────────


@pytest.mark.parametrize(
    "a, b, expected",
    [
        ("https://github.com/foo/bar", "http://github.com/foo/bar", True),
        ("https://github.com/foo/bar/", "https://github.com/foo/bar", True),
        ("HTTPS://GITHUB.COM/Foo/Bar", "https://github.com/Foo/Bar", True),
        ("https://github.com/foo/bar", "https://github.com/foo/baz", False),
        ("https://github.com/foo/bar?tab=readme", "https://github.com/foo/bar", False),
    ],
)
def test_urls_match_handles_scheme_case_and_trailing_slash(a, b, expected) -> None:
    assert _urls_match(a, b) is expected


def test_normalize_url_strips_trailing_slash_and_lowercases() -> None:
    assert _normalize_url("HTTPS://Example.COM/path/") == "http://example.com/path"


# ─── Gate 1: verdict_eligibility ─────────────────────────────────────


def _verdict_plan() -> SegmentPlan:
    """A plan whose narration includes the `verdict` beat."""
    return SegmentPlan(
        title="Verdict scene",
        narration=(
            "Verdict: Ship It on the install path. The receipts are on screen "
            "and the install lands in three commands."
        ),
        cues=(SegmentCue(anchor="Verdict", cue=BrowserCue(op="wander")),),
    )


def _non_verdict_plan() -> SegmentPlan:
    return SegmentPlan(
        title="Just looking",
        narration=(
            "Let me read the install section here. Three commands, copy button, "
            "clean. No final call yet — pure observation for now."
        ),
        cues=(SegmentCue(anchor="install section", cue=BrowserCue(op="point", target="text=Install")),),
    )


def test_verdict_gate_rejects_premature_verdict() -> None:
    """Narration is a verdict beat, scoreboard has only 1 category covered."""
    state = RepoRoastState(covered_beats=("about_claim",))
    with pytest.raises(ScenePlannerError, match="verdict scene not yet earned"):
        _check_verdict_eligibility_gate(_verdict_plan().narration, state)


def test_verdict_gate_allows_earned_verdict() -> None:
    """Three categories covered + demo_inspected + no open questions → allowed."""
    state = RepoRoastState(
        covered_beats=("about_claim", "install", "docs"),
    )
    # Should not raise.
    _check_verdict_eligibility_gate(_verdict_plan().narration, state)


def test_verdict_gate_skips_non_verdict_scenes() -> None:
    """Even with no evidence, a non-verdict scene must pass."""
    state = RepoRoastState()
    _check_verdict_eligibility_gate(_non_verdict_plan().narration, state)


def test_verdict_gate_skips_when_show_state_none() -> None:
    """Old call sites without show_state are unaffected."""
    _check_verdict_eligibility_gate(_verdict_plan().narration, None)


def test_verdict_gate_rejection_is_repairable() -> None:
    """The rejection phrase must be recognized by the repair loop."""
    state = RepoRoastState(covered_beats=("about_claim",))
    try:
        _check_verdict_eligibility_gate(_verdict_plan().narration, state)
        pytest.fail("expected rejection")
    except ScenePlannerError as e:
        assert _is_repairable_scene_error(e) is True


def test_verdict_gate_soft_pass_on_repair_attempt(caplog) -> None:
    """A premature verdict on a REPAIR attempt is logged as a warning
    and allowed through, instead of falling to safe_fallback.

    Live regression 2026-05-26 09:55: the LLM tried a premature
    verdict on its first attempt; the gate rejected; the repair
    attempt also slipped in a verdict; the gate rejected again →
    scene fell to safe_fallback's generic "Most repos do their best
    work below the hero" template. Operator feedback was that the
    bland fallback was worse than a slightly-early verdict. The soft
    pass on repair attempts keeps the real (specific, content-led)
    narration playing.

    First-attempt gate stays HARD so the LLM still gets corrective
    feedback — only the second attempt is allowed to slip.
    """
    import logging
    state = RepoRoastState(covered_beats=("about_claim",))
    with caplog.at_level(logging.WARNING, logger="showrunner.llm_scene_planner"):
        # Should NOT raise on repair attempt
        _check_verdict_eligibility_gate(
            _verdict_plan().narration,
            state,
            is_repair_attempt=True,
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("verdict_eligibility.soft_pass" in w for w in warnings), (
        f"expected soft_pass warning; got: {warnings}"
    )


# ─── Gate 2: forbidden_beat ──────────────────────────────────────────


def _install_plan_passive() -> SegmentPlan:
    return SegmentPlan(
        title="Re-read install",
        narration=(
            "Looking again at the install section. Three commands, copy button, "
            "no prerequisites wall. Letting the host see the install path now."
        ),
        cues=(SegmentCue(anchor="install section", cue=BrowserCue(op="point", target="text=Install")),),
    )


def _install_plan_with_page_change() -> SegmentPlan:
    return SegmentPlan(
        title="Open install file",
        narration=(
            "The install hits the README at the top. Going to open the install "
            "guide directly to see if the long form earns the short summary."
        ),
        cues=(
            SegmentCue(
                anchor="Going to open",
                cue=BrowserCue(op="click", target="element:5"),
            ),
        ),
    )


_NOOP_PAGE = PageSnapshot(url="https://github.com/foo/bar")


def test_forbidden_beat_gate_emits_soft_signal_without_raising(caplog) -> None:
    """Install beat already covered AND scene cue is passive → soft signal,
    no raise. The hard reject was removed (2026-05-26) after live data showed
    it caused planner_failure_alarm deadlocks when the LLM ran out of
    allowed beats on a single repo. Industry research (Anthropic, NovelAI,
    generative-agents papers) was unanimous: nobody uses hard-reject gates
    on covered-topic overlap. Soft signal in prompt + state object is the
    standard. The LLM still sees forbidden_next_beats in show_state.to_payload()
    and is nudged to pick from next_candidate_beats."""
    import logging

    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
        next_candidate_beats=("examples", "demo"),
    )
    plan = _install_plan_passive()
    with caplog.at_level(logging.INFO, logger="showrunner.llm_scene_planner"):
        _check_forbidden_beat_gate(plan.narration, plan, state, _NOOP_PAGE)  # no raise
    assert any("gate.soft_signal.forbidden_beat" in r.message for r in caplog.records)


def test_forbidden_beat_gate_allows_repeat_with_page_change() -> None:
    """Install beat covered BUT scene has a click cue with no
    benign-UI signal → allowed (moves to new evidence). 3c-1 added
    benign-UI detection; a click target that isn't a known UI label
    still counts as page-changing for backward compat."""
    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
        next_candidate_beats=("examples", "demo"),
    )
    plan = _install_plan_with_page_change()
    _check_forbidden_beat_gate(plan.narration, plan, state, _NOOP_PAGE)  # no raise


def test_forbidden_beat_gate_skips_when_no_overlap() -> None:
    """Scene covers a beat that is NOT forbidden — pass."""
    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
        next_candidate_beats=("examples", "demo"),
    )
    examples_plan = SegmentPlan(
        title="Read examples",
        narration="Opening the examples folder to see if these snippets actually run.",
        cues=(SegmentCue(anchor="examples folder", cue=BrowserCue(op="point", target="text=examples")),),
    )
    _check_forbidden_beat_gate(examples_plan.narration, examples_plan, state, _NOOP_PAGE)


def test_forbidden_beat_gate_no_longer_rejects() -> None:
    """Pinned for posterity: the historical 'repairable rejection' behavior
    was removed when the gate was softened to a no-raise signal. If a future
    change brings the hard reject back, this test will catch it — we now
    require the gate to NOT raise on the previously-rejected input."""
    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
    )
    plan = _install_plan_passive()
    # No exception expected — gate is now a soft signal.
    _check_forbidden_beat_gate(plan.narration, plan, state, _NOOP_PAGE)


# ─── Gate 3: visible_link_over_navigate ──────────────────────────────


def _page_with_visible_link(href: str) -> PageSnapshot:
    return PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        viewport_elements=(
            {
                "index": 5,
                "role": "link",
                "text": "README.md",
                "selector": "text=README.md",
                "affordances": ["click", "navigate", "read"],
                "href": href,
            },
            {
                "index": 7,
                "role": "button",
                "text": "Star",
                "selector": "role=button:Star",
                "affordances": ["click"],
                "href": None,
            },
        ),
    )


def _navigate_plan(target_url: str) -> SegmentPlan:
    return SegmentPlan(
        title="Open README",
        narration=(
            "Opening the README directly. The pitch lives at the top of this "
            "file and the receipts arrive about a screen below the hero."
        ),
        cues=(SegmentCue(anchor="Opening", cue=BrowserCue(op="navigate", target=target_url)),),
    )


def test_visible_link_gate_rejects_navigate_to_visible_url() -> None:
    """The navigate target URL matches a visible link's href → reject."""
    page = _page_with_visible_link("https://github.com/foo/bar/blob/main/README.md")
    plan = _navigate_plan("https://github.com/foo/bar/blob/main/README.md")
    with pytest.raises(ScenePlannerError, match="visible link is available"):
        _check_visible_link_over_navigate_gate(plan, page)


def test_visible_link_gate_matches_scheme_and_trailing_slash_variants() -> None:
    """URL normalization makes http/https and trailing-slash variants equal."""
    page = _page_with_visible_link("http://github.com/foo/bar/blob/main/README.md/")
    plan = _navigate_plan("https://github.com/foo/bar/blob/main/README.md")
    with pytest.raises(ScenePlannerError, match="visible link is available"):
        _check_visible_link_over_navigate_gate(plan, page)


def test_visible_link_gate_allows_navigate_to_non_visible_url() -> None:
    """No visible element has this href → navigate is the right move."""
    page = _page_with_visible_link("https://github.com/foo/bar/blob/main/README.md")
    plan = _navigate_plan("https://other-site.example/")
    _check_visible_link_over_navigate_gate(plan, page)


def test_visible_link_gate_ignores_non_navigate_cues() -> None:
    """A `click` cue to the same URL is fine — that IS the action we want."""
    page = _page_with_visible_link("https://github.com/foo/bar/blob/main/README.md")
    plan = SegmentPlan(
        title="Click README",
        narration="Clicking the README link to read the pitch on the next page.",
        cues=(SegmentCue(anchor="Clicking", cue=BrowserCue(op="click", target="element:5")),),
    )
    _check_visible_link_over_navigate_gate(plan, page)


def test_visible_link_gate_only_fires_when_element_is_clickable() -> None:
    """A page where the matching element has no click/navigate affordance
    (e.g. a read-only paragraph) should not trigger the gate."""
    page = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {
                "index": 2,
                "role": "p",
                "text": "This URL is mentioned in plain text",
                "selector": "text=URL",
                "affordances": ["read"],
                "href": "https://other.example/page",
            },
        ),
    )
    plan = _navigate_plan("https://other.example/page")
    _check_visible_link_over_navigate_gate(plan, page)  # no raise


def test_visible_link_gate_rejection_is_repairable() -> None:
    page = _page_with_visible_link("https://github.com/foo/bar/blob/main/README.md")
    plan = _navigate_plan("https://github.com/foo/bar/blob/main/README.md")
    try:
        _check_visible_link_over_navigate_gate(plan, page)
        pytest.fail("expected rejection")
    except ScenePlannerError as e:
        assert _is_repairable_scene_error(e) is True


# ─── Gate 4: narration/action mismatch ───────────────────────────────


def _scene_request_with_shots(*shots: tuple[str, BrowserCue]) -> BrowserSceneRequest:
    snapshot = PageSnapshot(url="https://example.com/")
    return BrowserSceneRequest(
        url="https://example.com/",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=tuple(
            AuthoredShot(narration=n, cue=c, anchor=None) for n, c in shots
        ),
    )


def test_action_mismatch_gate_rejects_let_me_click_with_point_cue() -> None:
    """Final-shot first-person 'let me click' + passive `point` cue → reject."""
    request = _scene_request_with_shots(
        ("This README has three good things going for it.", BrowserCue(op="scroll", value="down")),
        ("Let me click the install link so we can read it directly.", BrowserCue(op="point", target="text=Install")),
    )
    with pytest.raises(ScenePlannerError, match="narration claims a visible action"):
        _check_narration_action_mismatch_gate(request)


def test_action_mismatch_gate_allows_matching_click_cue() -> None:
    """Action verb in narration + `click` cue → matched, no rejection."""
    request = _scene_request_with_shots(
        ("Pitch is sharp at the top.", BrowserCue(op="scroll", value="down")),
        ("Let me click the install link to read the long form.", BrowserCue(op="click", target="element:5")),
    )
    _check_narration_action_mismatch_gate(request)


def test_action_mismatch_gate_allows_passive_narration_with_passive_cue() -> None:
    """Reading narration + `point` cue → fine."""
    request = _scene_request_with_shots(
        ("Pitch is sharp at the top.", BrowserCue(op="scroll", value="down")),
        ("Reading the install section here. Three commands, clean.", BrowserCue(op="point", target="text=Install")),
    )
    _check_narration_action_mismatch_gate(request)


def test_action_mismatch_gate_does_not_fire_on_intent_in_first_shot() -> None:
    """Action verb in shot 1 but last shot is passive narration — no rejection.
    Only the FINAL shot's narration is checked for the mismatch."""
    request = _scene_request_with_shots(
        ("Let me open the README in a second.", BrowserCue(op="scroll", value="down")),
        ("Reading the headlines first.", BrowserCue(op="point", target="text=Headline")),
    )
    _check_narration_action_mismatch_gate(request)


def test_action_mismatch_gate_skips_when_no_authored_shots() -> None:
    """Scenes without authored_shots (templated path) are unaffected."""
    snapshot = PageSnapshot(url="https://example.com/")
    request = BrowserSceneRequest(
        url="https://example.com/", topic="x", source_label="x", snapshot=snapshot,
    )
    _check_narration_action_mismatch_gate(request)


def test_action_mismatch_gate_rejection_is_repairable() -> None:
    request = _scene_request_with_shots(
        ("Pitch is sharp.", BrowserCue(op="scroll", value="down")),
        ("I'll click the README link.", BrowserCue(op="wander")),
    )
    try:
        _check_narration_action_mismatch_gate(request)
        pytest.fail("expected rejection")
    except ScenePlannerError as e:
        assert _is_repairable_scene_error(e) is True
