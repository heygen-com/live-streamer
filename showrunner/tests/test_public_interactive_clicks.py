"""Tests for 3c-1: benign UI clicks on whitelisted public demo hosts.

Two surfaces:
- Director: clicks on benign UI buttons are allowed on YELLOW-tier
  hosts that opt into `DirectorPolicy.public_interactive_hosts`.
  Non-click ops (type/press/hotkey) stay GREEN-only. Non-whitelisted
  YELLOW hosts continue to reject all clicks.
- Planner: a benign UI click is LOCAL — does NOT satisfy the
  forbidden-beat gate's "moves to new evidence" exemption. A real
  link click DOES satisfy it.
"""

from __future__ import annotations

import pytest

from showrunner.browser_director import (
    BENIGN_UI_BUTTON_LABELS,
    AuthoredShot,
    BrowserDirector,
    BrowserSceneError,
    BrowserSceneRequest,
    DirectorPolicy,
    PageSnapshot,
    _click_target_is_benign_ui,
)
from showrunner.cues import BrowserCue
from showrunner.llm_scene_planner import (
    ScenePlannerError,
    _check_forbidden_beat_gate,
    _scene_moves_to_new_evidence,
)
from showrunner.segment_plan import SegmentCue, SegmentPlan
from showrunner.show_state import RepoRoastState


# ─── _click_target_is_benign_ui ──────────────────────────────────────


@pytest.mark.parametrize(
    "target, expected",
    [
        ("text=NEXT", True),
        ("text=Got it", True),
        ("text=Close", True),
        ("text=Don't show again", True),
        ("text='Got it'", True),  # quoted form
        ("text=\"Got it\"", True),
        ("text=GOT IT", True),  # case-insensitive
        ("text=Buy now", False),
        ("text=Sign in", False),
        ("text=README.md", False),
        ("text=Accept", False),  # dropped post-3c (cookie/ToS-banner risk)
        ("text=I agree", False),  # dropped post-3c
        ("css=#submit", False),
        ("", False),
        (None, False),
    ],
)
def test_click_target_is_benign_ui_for_text_targets(target, expected) -> None:
    cue = BrowserCue(op="click", target=target)
    assert _click_target_is_benign_ui(cue, None) is expected


def test_click_target_is_benign_ui_for_element_n_lookup() -> None:
    snapshot = PageSnapshot(
        url="https://demo.example.com",
        viewport_elements=(
            {"index": 3, "role": "button", "text": "NEXT", "affordances": ["click"]},
            {"index": 4, "role": "button", "text": "Buy now", "affordances": ["click"]},
        ),
    )
    benign_cue = BrowserCue(op="click", target="element:3")
    transactional_cue = BrowserCue(op="click", target="element:4")
    assert _click_target_is_benign_ui(benign_cue, snapshot) is True
    assert _click_target_is_benign_ui(transactional_cue, snapshot) is False


def test_click_target_is_benign_ui_returns_false_for_unknown_element() -> None:
    snapshot = PageSnapshot(url="https://demo.example.com", viewport_elements=())
    cue = BrowserCue(op="click", target="element:99")
    assert _click_target_is_benign_ui(cue, snapshot) is False


def test_benign_label_set_does_not_include_transactional_terms() -> None:
    """Safety guard: the canonical label set must not allow anything
    that could complete a transaction or hand over data."""
    forbidden = {"sign in", "log in", "buy", "purchase", "subscribe",
                 "submit", "send", "checkout", "confirm payment"}
    assert not (forbidden & BENIGN_UI_BUTTON_LABELS)


# ─── Director — YELLOW + whitelisted + benign UI → allow click ──────


def _director_with_demo_hosts(*hosts: str) -> BrowserDirector:
    return BrowserDirector(
        policy=DirectorPolicy(public_interactive_hosts=frozenset(hosts)),
    )


def _scene_with_yellow_modal_click(button_label: str = "NEXT") -> BrowserSceneRequest:
    snapshot = PageSnapshot(
        url="https://demo.example.com/",
        title="Demo",
        viewport_elements=(
            {"index": 5, "role": "button", "text": button_label, "affordances": ["click"]},
        ),
    )
    return BrowserSceneRequest(
        url="https://demo.example.com/",
        topic="demo onboarding inspection",
        source_label="demo",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Dismissing this onboarding modal so the actual product can take the camera. "
                    "I want to see the graph itself, not a marketing tutorial about the graph."
                ),
                cue=BrowserCue(op="click", target="element:5"),
                anchor="onboarding modal",
            ),
        ),
    )


def test_director_allows_benign_yellow_click_on_whitelisted_host() -> None:
    director = _director_with_demo_hosts("demo.example.com")
    request = _scene_with_yellow_modal_click()
    plan = director.build_scene(request)  # no raise
    assert plan.cues, "scene should compile when click is allowed"


def test_director_allows_benign_yellow_click_on_subdomain_of_whitelisted_host() -> None:
    director = _director_with_demo_hosts("example.com")
    request = _scene_with_yellow_modal_click()
    plan = director.build_scene(request)
    assert plan.cues


def test_director_blocks_yellow_click_when_host_not_whitelisted() -> None:
    """Default policy has empty allowlist; click on yellow tier rejected."""
    director = BrowserDirector()
    request = _scene_with_yellow_modal_click()
    with pytest.raises(BrowserSceneError, match="only allowed on GREEN"):
        director.build_scene(request)


def test_director_blocks_yellow_click_on_non_benign_button_even_when_whitelisted() -> None:
    """Allowlisting demo.example.com does NOT grant a free click on
    arbitrary buttons — only the benign-UI label set."""
    director = _director_with_demo_hosts("demo.example.com")
    request = _scene_with_yellow_modal_click(button_label="Buy now")
    with pytest.raises(BrowserSceneError, match="only allowed on GREEN"):
        director.build_scene(request)


def test_director_blocks_yellow_type_press_hotkey_even_on_whitelisted_host() -> None:
    """The allowlist is for `click` only. `type`/`press`/`hotkey`
    stay GREEN-only — we don't want the avatar typing into yellow
    inputs."""
    director = _director_with_demo_hosts("demo.example.com")
    snapshot = PageSnapshot(
        url="https://demo.example.com/",
        viewport_elements=(
            {"index": 5, "role": "textbox", "text": "Email", "affordances": ["type"]},
        ),
    )
    request = BrowserSceneRequest(
        url="https://demo.example.com/",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "I'd love to fill in this email field but that would be a transaction. "
                    "The avatar narrates from the camera, never types secrets into a yellow page."
                ),
                cue=BrowserCue(op="type", target="element:5", value="hi@example.com"),
                anchor="email field",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="only allowed on GREEN"):
        director.build_scene(request)


def test_director_still_allows_green_clicks_unchanged() -> None:
    """3c-1 must not regress GREEN-tier click behavior."""
    director = BrowserDirector()
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        viewport_elements=(
            {"index": 2, "role": "link", "text": "README.md", "affordances": ["click", "navigate"]},
        ),
    )
    request = BrowserSceneRequest(
        url="https://github.com/foo/bar",
        topic="readme inspection",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Clicking into the README to read the pitch in long form. "
                    "If the install section earns the pitch we keep going; otherwise we roast."
                ),
                cue=BrowserCue(op="click", target="element:2"),
                anchor="Clicking into",
            ),
        ),
    )
    plan = director.build_scene(request)
    assert plan.cues


# ─── Planner — benign UI click does NOT satisfy "moves to new evidence" ──


def _passive_plan_with_benign_click(button_label: str = "NEXT") -> tuple[SegmentPlan, PageSnapshot]:
    snapshot = PageSnapshot(
        url="https://demo.example.com/",
        viewport_elements=(
            {"index": 5, "role": "button", "text": button_label, "affordances": ["click"]},
        ),
    )
    plan = SegmentPlan(
        title="Re-narrate install on the demo page",
        narration=(
            "Looking at the install section here. Three commands, copy button, "
            "no prerequisites wall. Same install we already covered."
        ),
        cues=(SegmentCue(anchor="install section", cue=BrowserCue(op="click", target="element:5")),),
    )
    return plan, snapshot


def _real_link_plan() -> tuple[SegmentPlan, PageSnapshot]:
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 5, "role": "link", "text": "Installation guide",
             "affordances": ["click", "navigate"], "href": "https://github.com/foo/bar/INSTALL.md"},
        ),
    )
    plan = SegmentPlan(
        title="Open the dedicated install file",
        narration=(
            "Opening the dedicated install file now. The summary in the README is short; "
            "let me see if the long form earns the same compliment."
        ),
        cues=(SegmentCue(anchor="Opening", cue=BrowserCue(op="click", target="element:5")),),
    )
    return plan, snapshot


def test_scene_moves_to_new_evidence_rejects_benign_click() -> None:
    plan, snapshot = _passive_plan_with_benign_click()
    assert _scene_moves_to_new_evidence(plan, snapshot) is False


def test_scene_moves_to_new_evidence_accepts_link_click() -> None:
    plan, snapshot = _real_link_plan()
    assert _scene_moves_to_new_evidence(plan, snapshot) is True


def test_scene_moves_to_new_evidence_accepts_navigate_cue() -> None:
    snapshot = PageSnapshot(url="https://github.com/foo/bar")
    plan = SegmentPlan(
        title="Navigate to docs",
        narration="placeholder narration of sufficient length to compile, etc.",
        cues=(SegmentCue(anchor="placeholder", cue=BrowserCue(op="navigate", target="https://docs.foo.example/")),),
    )
    assert _scene_moves_to_new_evidence(plan, snapshot) is True


def test_forbidden_beat_gate_softly_signals_on_benign_click_with_covered_beat(caplog) -> None:
    """The 3b edge case: a click on a modal NEXT is LOCAL (does not move
    to new evidence). Historical behavior: hard reject. Current behavior
    (2026-05-26): soft signal only. The local modal dismiss is correctly
    detected (else the page-change escape would suppress the signal), but
    the signal is now a log line, not an exception."""
    import logging

    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
        next_candidate_beats=("examples", "demo"),
    )
    plan, snapshot = _passive_plan_with_benign_click()
    with caplog.at_level(logging.INFO, logger="showrunner.llm_scene_planner"):
        _check_forbidden_beat_gate(plan.narration, plan, state, snapshot)  # no raise
    assert any("gate.soft_signal.forbidden_beat" in r.message for r in caplog.records)


def test_forbidden_beat_gate_allows_link_click_on_covered_beat() -> None:
    """A real link click on a covered beat is fine — host is moving
    to new evidence (the dedicated install file)."""
    state = RepoRoastState(
        covered_beats=("install",),
        forbidden_next_beats=("install",),
        next_candidate_beats=("examples", "demo"),
    )
    plan, snapshot = _real_link_plan()
    _check_forbidden_beat_gate(plan.narration, plan, state, snapshot)  # no raise
