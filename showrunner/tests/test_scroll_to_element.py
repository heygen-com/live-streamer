"""Tests for the `scroll_to_element` op (3e).

Bridges the gap between `scroll_to_anchor` (only works on enumerated
repo_map anchors) and generic `scroll` (relative, semantically blind).
Use case: avatar says "look at the install command" → cue lands the
camera ON that specific visible element instead of guessing with
`scroll: far_down`.
"""

from __future__ import annotations

import pytest

from showrunner.browser_director import (
    AuthoredShot,
    BrowserDirector,
    BrowserSceneError,
    BrowserSceneRequest,
    PageSnapshot,
)
from showrunner.cues import ALLOWED_OPS, BrowserCue
from showrunner.segment_plan import SegmentCue, SegmentPlan, compile_segment


def _snapshot_with_elements() -> PageSnapshot:
    return PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        viewport_elements=(
            {"index": 1, "text": "Pitch heading", "selector": "text=Pitch heading",
             "affordances": ["read"], "href": None},
            {"index": 14, "text": "uv add understand-anything", "selector": "css=#install code",
             "affordances": ["read"], "href": None},
        ),
    )


def _scene_with(cue: BrowserCue) -> BrowserSceneRequest:
    snapshot = _snapshot_with_elements()
    return BrowserSceneRequest(
        url=snapshot.url,
        topic="install path",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "The install command lives one viewport below the hero animation, "
                    "and the camera should land directly on it so the audience can read along."
                ),
                cue=cue,
                anchor="install command lives",
            ),
        ),
    )


def test_scroll_to_element_is_in_allowed_ops() -> None:
    assert "scroll_to_element" in ALLOWED_OPS


def test_director_accepts_scroll_to_element_with_valid_index() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        _scene_with(BrowserCue(op="scroll_to_element", target="element:14"))
    )
    # Compile to confirm the plan is downstream-safe.
    compile_segment(plan)
    assert any(c.cue.op == "scroll_to_element" for c in plan.cues)
    # Director keeps cue.target as `element:N` for logging clarity,
    # writes the live-DOM selector to cue.value so the executor can
    # call Playwright's scrollIntoView directly. Same shape as
    # scroll_to_anchor — and the same "live resolution, no frozen
    # coordinates" philosophy.
    assert plan.cues[0].cue.target == "element:14"
    assert plan.cues[0].cue.value == "css=#install code"


def test_director_rejects_scroll_to_element_without_target() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="requires a target element:N"):
        director.build_scene(
            _scene_with(BrowserCue(op="scroll_to_element", target=""))
        )


def test_director_rejects_scroll_to_element_with_wrong_target_form() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="target must be element:N"):
        director.build_scene(
            _scene_with(BrowserCue(op="scroll_to_element", target="text=Install"))
        )


def test_director_rejects_scroll_to_element_with_unknown_index() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="not in current_viewport.visible_elements"):
        director.build_scene(
            _scene_with(BrowserCue(op="scroll_to_element", target="element:99"))
        )


def test_director_rejects_scroll_to_element_when_no_viewport_elements() -> None:
    """If the snapshot has an empty viewport_elements list, no element:N
    can be valid — reject with a clear message."""
    director = BrowserDirector()
    request = BrowserSceneRequest(
        url="https://github.com/foo/bar",
        topic="x",
        source_label="x",
        snapshot=PageSnapshot(url="https://github.com/foo/bar"),
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Headline lives at the top, and the camera should land on it before "
                    "the host reads the receipt out loud on stream right this second."
                ),
                cue=BrowserCue(op="scroll_to_element", target="element:14"),
                anchor="Headline lives",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="no viewport_elements available"):
        director.build_scene(request)


def test_scroll_to_element_is_treated_as_viewport_changing_cue() -> None:
    """Same rule as `scroll` and `scroll_to_anchor`: must be the LAST
    visual cue in a scene. A `point` or `click` after a scroll_to_element
    would target a stale snapshot, so the director rejects."""
    director = BrowserDirector()
    snapshot = _snapshot_with_elements()
    request = BrowserSceneRequest(
        url=snapshot.url,
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration="First the camera lands on the install block, then we read the heading.",
                cue=BrowserCue(op="scroll_to_element", target="element:14"),
                anchor="camera lands",
            ),
            AuthoredShot(
                narration="Then we point at the pitch line that was already on screen earlier.",
                cue=BrowserCue(op="point", target="element:1"),
                anchor="pitch line",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="not allowed after a scroll"):
        director.build_scene(request)


def test_scroll_to_element_followed_by_wander_is_allowed() -> None:
    """The post-scroll safe-ops are `wander` only. wander after
    scroll_to_element should NOT be rejected."""
    director = BrowserDirector()
    snapshot = _snapshot_with_elements()
    request = BrowserSceneRequest(
        url=snapshot.url,
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Camera lands directly on the install block so the audience can read "
                    "the actual command without scrolling through five paragraphs first."
                ),
                cue=BrowserCue(op="scroll_to_element", target="element:14"),
                anchor="lands directly",
            ),
            AuthoredShot(
                narration=(
                    "Cursor drifts while we read — three lines, copy button, no prerequisites "
                    "wall — that is the entire install path on a single, honest line of text."
                ),
                cue=BrowserCue(op="wander"),
                anchor="Cursor drifts",
            ),
        ),
    )
    plan = director.build_scene(request)
    assert [c.cue.op for c in plan.cues] == ["scroll_to_element", "wander"]
