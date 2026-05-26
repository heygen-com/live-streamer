"""Tests for the director polish pass: intro rotation, scroll, lead_ms."""

from __future__ import annotations

import pytest

from showrunner.browser_director import (
    BrowserDirector,
    BrowserSceneRequest,
    PageSnapshot,
    _LEAD_MS_DEFAULTS,
    _pick_intro_pair,
    _with_default_lead,
)
from showrunner.browser_executor import _parse_scroll_amount
from showrunner.cues import BrowserCue


def _green_snapshot() -> PageSnapshot:
    return PageSnapshot(url="https://github.com/trending", title="trending", visible_text="hello")


def test_intro_rotation_picks_different_phrases_across_topics() -> None:
    seen = set()
    for topic in ("trending", "wikipedia article on bees", "arxiv recent", "playwright docs", "fastapi"):
        intro, _ = _pick_intro_pair(topic, seed=42)
        seen.add(intro.format(topic=topic))
    # 5 topics should hit at least 3 distinct intros given 8-variant pool + sha1 mixing
    assert len(seen) >= 3


def test_intro_rotation_deterministic_with_seed() -> None:
    a = _pick_intro_pair("trending", seed=7)
    b = _pick_intro_pair("trending", seed=7)
    assert a == b


def test_template_path_uses_rotated_intro_not_fixed_phrase() -> None:
    director = BrowserDirector(intro_seed=12345)
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=_green_snapshot(),
        )
    )
    # The intro should NOT be the old hardcoded "I am opening trending now"
    assert "I am opening trending now" not in plan.narration
    # It should still mention the topic
    assert "trending" in plan.narration.lower()


def test_with_default_lead_applied_to_click() -> None:
    cue = _with_default_lead(BrowserCue(op="click", target="text=Read more"))
    assert cue.lead_ms == _LEAD_MS_DEFAULTS["click"]
    assert cue.lead_ms < 0


def test_with_default_lead_respects_explicit_lead() -> None:
    cue = _with_default_lead(BrowserCue(op="click", target="text=Read more", lead_ms=-1234))
    assert cue.lead_ms == -1234  # explicit value preserved


def test_with_default_lead_normalizes_positive_authored_lead() -> None:
    cue = _with_default_lead(BrowserCue(op="highlight", target="text=Read more", lead_ms=1800))
    assert cue.lead_ms == _LEAD_MS_DEFAULTS["highlight"]
    assert cue.lead_ms < 0


def test_with_default_lead_noop_for_zero_default_ops() -> None:
    cue = _with_default_lead(BrowserCue(op="back"))
    assert cue.lead_ms == 0


def test_template_navigate_cue_uses_lead_ms_zero_for_navigate() -> None:
    director = BrowserDirector(intro_seed=1)
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=_green_snapshot(),
        )
    )
    navigate_cues = [c for c in plan.cues if c.cue.op == "navigate"]
    assert navigate_cues
    assert navigate_cues[0].cue.lead_ms == 0  # navigate has 0 default


def test_template_highlight_cue_has_negative_lead_ms() -> None:
    director = BrowserDirector(intro_seed=1)
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            highlight="Top of the list",
            snapshot=_green_snapshot(),
        )
    )
    highlight_cues = [c for c in plan.cues if c.cue.op == "highlight"]
    assert highlight_cues
    assert highlight_cues[0].cue.lead_ms < 0


def test_scroll_amount_down_uses_viewport_proportional() -> None:
    # Default viewport 800px -> ~72% scroll with enough visual overlap.
    assert _parse_scroll_amount("down", viewport_height=800) == 576
    # Larger viewport scales up
    assert _parse_scroll_amount("down", viewport_height=1080) == 777


def test_scroll_amount_far_down_jumps_past_hero() -> None:
    one_page = _parse_scroll_amount("down", viewport_height=800)
    far = _parse_scroll_amount("far_down", viewport_height=800)
    assert far > one_page
    assert far >= 720  # plenty to clear a compact hero


def test_scroll_amount_default_min_floor() -> None:
    # Even with absurd small viewport, default scroll is still visible.
    assert _parse_scroll_amount(None, viewport_height=100) >= 360


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("up", -576),
        ("page_down", 576),
        ("123", 123),
        ("scroll_down", 576),
        ("", 576),
    ],
)
def test_scroll_amount_variants(raw: str, expected: int) -> None:
    assert _parse_scroll_amount(raw, viewport_height=800) == expected
