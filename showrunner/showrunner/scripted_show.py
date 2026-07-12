"""Scripted first-show content for the browser streamer demo."""

from __future__ import annotations

from pathlib import Path

from .cues import BrowserCue
from .segment_plan import SegmentCue, SegmentPlan


_DEMO_SURFACE = Path(__file__).resolve().parents[1] / "demo" / "live_research_surface.html"


def demo_surface_path() -> Path:
    return _DEMO_SURFACE


def demo_surface_uri() -> str:
    return _DEMO_SURFACE.as_uri()


def scripted_demo_plans() -> tuple[SegmentPlan, ...]:
    surface = demo_surface_uri()
    return (
        SegmentPlan(
            title="Open The Desk",
            source="scripted_demo",
            narration=(
                "Quartz signal vector starts now. I am opening the live research desk. "
                "First I will type launch timing, then I will highlight the latency timeline."
            ),
            cues=(
                SegmentCue(anchor="opening", cue=BrowserCue(op="navigate", target=surface)),
                SegmentCue(anchor="type launch timing", cue=BrowserCue(op="type", target="css=#topic-box", value="launch timing")),
                SegmentCue(anchor="latency timeline", cue=BrowserCue(op="highlight", target="css=#latency-timeline")),
            ),
        ),
        SegmentPlan(
            title="Inspect The API",
            source="scripted_demo",
            narration=(
                "Now I am switching into the docs lane. "
                "The important part is the word timestamp stream, because that is what lets the browser move on the spoken beat."
            ),
            cues=(
                SegmentCue(anchor="docs lane", cue=BrowserCue(op="click", target="css=#docs-nav")),
                SegmentCue(anchor="word timestamp stream", cue=BrowserCue(op="highlight", target="css=#word-stream-card")),
            ),
        ),
        SegmentPlan(
            title="Operator Check",
            source="scripted_demo",
            narration=(
                "I am going to scroll down into the operator checklist. "
                "This is where the stream proves it is not just a canned video: every cue is a live browser command."
            ),
            cues=(
                SegmentCue(anchor="scroll down", cue=BrowserCue(op="scroll", target="down")),
                SegmentCue(anchor="operator checklist", cue=BrowserCue(op="highlight", target="css=#operator-checklist")),
            ),
        ),
    )


def expected_action_count(plans: tuple[SegmentPlan, ...]) -> int:
    return sum(len(plan.cues) for plan in plans)
