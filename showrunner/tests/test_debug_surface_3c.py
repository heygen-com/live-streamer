"""Tests for 3c-3 debug surface additions.

Three new signals:
- `categorize_rejection_reason()` — map a free-text rejection reason
  to a stable category code.
- `_click_vs_navigate_decision()` — classify scenes by primary
  visible action.
- `arc_milestone` debug event — fires when `demo_seen` or
  `demo_inspected` flips from false to true.
"""

from __future__ import annotations

import pytest

from showrunner.autonomous_loop import _click_vs_navigate_decision
from showrunner.browser_director import (
    AuthoredShot,
    BrowserSceneRequest,
    PageSnapshot,
)
from showrunner.cues import BrowserCue
from showrunner.llm_scene_planner import (
    ScenePlannerResult,
    categorize_rejection_reason,
)
from showrunner.segment_plan import SegmentCue, SegmentPlan


# ─── categorize_rejection_reason ─────────────────────────────────────


@pytest.mark.parametrize(
    "reason, expected",
    [
        # 3b enforcement gates
        ("director produced invalid segment: verdict scene not yet earned — ...", "verdict_blocked"),
        ("director produced invalid segment: covers a beat already covered (install); pick...", "forbidden_beat"),
        ("director produced invalid segment: visible link is available — the URL ...", "visible_link_over_navigate"),
        ("director produced invalid segment: narration claims a visible action but the cue ...", "narration_action_mismatch"),
        # 3a anti-repeat
        ("director produced invalid segment: narration repeats earlier scene phrase 'X' ...", "repetition"),
        ("director produced invalid segment: '...' (and 4 other phrases already used in this repo arc...)", "repetition"),
        # Length / shape
        ("director produced invalid segment: segment is too long: 23.6s exceeds 20s hard cap", "segment_length"),
        ("director produced invalid segment: segment is too short: 12.4s is below 17s minimum", "segment_length"),
        ("director produced invalid segment: segment is too wordy: 55 spoken words exceeds 52-word planner target", "segment_length"),
        # Cue / target shape
        ("director rejected authored scene: shot[0] navigate must be the final shot", "final_shot_rule"),
        ("director rejected authored scene: shot[1].cue is invalid: ...", "invalid_cue"),
        ("director rejected authored scene: shot[0] click cue requires target", "missing_target"),
        ("director rejected authored scene: shot[0] click target is not visible in the current viewport: text=X", "offscreen_target"),
        ("director produced invalid segment: GitHub repo narration over-focuses on metadata", "github_metadata"),
        ("director rejected authored scene: navigate to PDF-like URL rejected ...", "pdf_url"),
        ("director rejected authored scene: shot[1] cue 'navigate' is not allowed after a scroll changed the viewport", "post_scroll_visual"),
        ("director rejected authored scene: shot[0] click is only allowed on GREEN-tier pages ...", "yellow_tier_action"),
        # Unknown
        ("something totally unrelated", "unknown"),
        ("", "unknown"),
    ],
)
def test_categorize_rejection_reason(reason: str, expected: str) -> None:
    assert categorize_rejection_reason(reason) == expected


# ─── _click_vs_navigate_decision ─────────────────────────────────────


def _scene_with(cues: list[SegmentCue], snapshot: PageSnapshot | None = None) -> ScenePlannerResult:
    plan = SegmentPlan(
        title="test",
        narration="placeholder narration text of sufficient length to compile.",
        cues=tuple(cues),
    )
    snap = snapshot or PageSnapshot(url="https://example.com/")
    request = BrowserSceneRequest(
        url="https://example.com/",
        topic="x",
        source_label="x",
        snapshot=snap,
    )
    return ScenePlannerResult(request=request, plan=plan, raw_response="{}")


def test_click_vs_navigate_decision_visible_click_link() -> None:
    """A click on a non-benign target → real link click."""
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="click", target="element:3"))])
    assert _click_vs_navigate_decision(scene) == "visible_click_link"


def test_click_vs_navigate_decision_visible_click_ui_for_modal_button() -> None:
    """A click on text=NEXT → modal/UI click."""
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="click", target="text=NEXT"))])
    assert _click_vs_navigate_decision(scene) == "visible_click_ui"


def test_click_vs_navigate_decision_direct_navigate() -> None:
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="navigate", target="https://docs.example/"))])
    assert _click_vs_navigate_decision(scene) == "direct_navigate"


def test_click_vs_navigate_decision_google_search_is_direct_navigate() -> None:
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="google_search", value="claude code stream"))])
    assert _click_vs_navigate_decision(scene) == "direct_navigate"


def test_click_vs_navigate_decision_scroll_to_anchor() -> None:
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-03"))])
    assert _click_vs_navigate_decision(scene) == "scroll_to_anchor"


def test_click_vs_navigate_decision_scroll_only() -> None:
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="scroll", value="down"))])
    assert _click_vs_navigate_decision(scene) == "scroll_only"


def test_click_vs_navigate_decision_passive() -> None:
    scene = _scene_with([SegmentCue(anchor="x", cue=BrowserCue(op="point", target="text=Install"))])
    assert _click_vs_navigate_decision(scene) == "passive"


def test_click_vs_navigate_decision_link_click_wins_over_passive() -> None:
    """Higher-weight visible action wins when multiple cues are present."""
    scene = _scene_with([
        SegmentCue(anchor="x", cue=BrowserCue(op="point", target="text=Install")),
        SegmentCue(anchor="y", cue=BrowserCue(op="click", target="element:5")),
    ])
    assert _click_vs_navigate_decision(scene) == "visible_click_link"


def test_click_vs_navigate_decision_link_click_wins_over_modal_click() -> None:
    """A real link click outranks a benign UI click in the same scene."""
    snapshot = PageSnapshot(
        url="https://demo.example/",
        viewport_elements=(
            {"index": 3, "text": "NEXT", "affordances": ["click"]},
            {"index": 5, "text": "README.md", "affordances": ["click", "navigate"]},
        ),
    )
    scene = _scene_with(
        [
            SegmentCue(anchor="x", cue=BrowserCue(op="click", target="element:3")),  # UI
            SegmentCue(anchor="y", cue=BrowserCue(op="click", target="element:5")),  # link
        ],
        snapshot=snapshot,
    )
    assert _click_vs_navigate_decision(scene) == "visible_click_link"


# ─── arc_milestone debug event ───────────────────────────────────────


def _demo_scene() -> ScenePlannerResult:
    """A primary-LLM scene on a demo page with critique signal — flips
    both demo_seen AND demo_inspected on the first call."""
    snapshot = PageSnapshot(url="https://demo.example.com/", title="Live demo")
    request = BrowserSceneRequest(
        url="https://demo.example.com/",
        topic="demo inspection",
        source_label="primary",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Pointing at the interactive graph here. Eight labeled layers and a "
                    "fifteen-step tour. One concrete fix: add an expected output snippet."
                ),
                cue=BrowserCue(op="point", target="text=interactive"),
                anchor="Pointing at",
            ),
        ),
    )
    plan = SegmentPlan(
        title="Inspect demo",
        narration=(
            "Pointing at the interactive graph here. Eight labeled layers and a "
            "fifteen-step tour. One concrete fix: add an expected output snippet."
        ),
        cues=(SegmentCue(anchor="Pointing at", cue=BrowserCue(op="point", target="text=interactive")),),
        source=None,
    )
    return ScenePlannerResult(request=request, plan=plan, raw_response="{}")


def _build_minimal_loop(*, on_debug, tmp_path):
    """Construct an AutonomousLoop with the lightest legit deps so we
    can drive `_refresh_show_state_after_push` directly."""
    from showrunner.autonomous_loop import AutonomousLoop, AutonomousLoopConfig
    from showrunner.commit_queue import CommitQueue
    from showrunner.event_log import EventLog
    from showrunner.runtime import ShowrunnerRuntime
    from tests.test_autonomous_loop import _FakeExecutor, _FakeProducer, _ScriptedPlanner

    event_log = EventLog(tmp_path / "events.sqlite")
    event_log.open()
    runtime = ShowrunnerRuntime(
        queue=CommitQueue(event_log=event_log),
        producer=_FakeProducer(),
    )
    return AutonomousLoop(
        executor=_FakeExecutor(),
        planner=_ScriptedPlanner([]),
        runtime=runtime,
        event_log=event_log,
        config=AutonomousLoopConfig(max_scenes=1, timeout_sec=1.0),
        on_debug_event=on_debug,
    )


def test_arc_milestone_event_fires_when_demo_seen_flips(tmp_path) -> None:
    """First scene on a demo page → `arc_milestone` event with
    milestone='demo_seen'. Same scene also fires demo_inspected
    because it includes a critique label (missing_expected_output)."""
    captured: list[tuple[str, dict[str, object]]] = []
    loop = _build_minimal_loop(
        on_debug=lambda k, p: captured.append((k, p)),
        tmp_path=tmp_path,
    )
    loop._refresh_show_state_after_push(_demo_scene())

    milestones = [p for (k, p) in captured if k == "arc_milestone"]
    kinds = [m["milestone"] for m in milestones]
    assert "demo_seen" in kinds, f"expected demo_seen; got {kinds}"
    # The scene also carries a critique → demo_inspected flips too.
    assert "demo_inspected" in kinds, f"expected demo_inspected; got {kinds}"


def test_arc_milestone_event_does_not_double_fire(tmp_path) -> None:
    """Calling refresh twice with the same demo scene only emits the
    milestones once — they're transitions, not levels."""
    captured: list[tuple[str, dict[str, object]]] = []
    loop = _build_minimal_loop(
        on_debug=lambda k, p: captured.append((k, p)),
        tmp_path=tmp_path,
    )
    loop._refresh_show_state_after_push(_demo_scene())
    loop._refresh_show_state_after_push(_demo_scene())

    demo_seen_events = [
        p for (k, p) in captured if k == "arc_milestone" and p["milestone"] == "demo_seen"
    ]
    assert len(demo_seen_events) == 1, (
        f"demo_seen should fire exactly once; got {len(demo_seen_events)}"
    )
