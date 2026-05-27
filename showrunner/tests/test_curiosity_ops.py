"""Unit tests for Phase B: new cue ops + curiosity intent compilation."""

from __future__ import annotations

import json

import pytest

from showrunner.browser_director import (
    BrowserDirector,
    BrowserSceneRequest,
    CuriosityIntent,
    PageSnapshot,
)
from showrunner.cues import ALLOWED_OPS, BrowserCue, CuePayloadError, parse_payload
from showrunner.llm_scene_planner import ScenePlannerError, parse_scene_request


def test_new_ops_in_allowed_set() -> None:
    """Curiosity / browser-history ops that should be in ALLOWED_OPS.
    `press` and `hotkey` were removed in 3e — neither has fired in any
    live run and benign-modal-click handles the dismiss case already."""
    assert "back" in ALLOWED_OPS
    assert "forward" in ALLOWED_OPS
    assert "new_tab" in ALLOWED_OPS
    assert "close_tab" in ALLOWED_OPS
    assert "switch_tab" in ALLOWED_OPS
    assert "navigate_address_bar" in ALLOWED_OPS
    assert "google_search" in ALLOWED_OPS
    assert "wander" in ALLOWED_OPS


def test_removed_ops_no_longer_in_allowed_set() -> None:
    """3e cleanup: wait/press/hotkey were removed from the toolset.
    `wait` was invisible-on-camera and let the LLM cop out of choosing
    a visible action; `press`/`hotkey` never fired in any run."""
    assert "wait" not in ALLOWED_OPS
    assert "press" not in ALLOWED_OPS
    assert "hotkey" not in ALLOWED_OPS


def test_parse_payload_accepts_back_with_no_target() -> None:
    cue = parse_payload(json.dumps({"op": "back"}))
    assert cue.op == "back"
    assert cue.target is None


def test_parse_payload_rejects_unknown_op_after_extension() -> None:
    with pytest.raises(CuePayloadError):
        parse_payload(json.dumps({"op": "teleport"}))


def test_director_compiles_new_tab_curiosity_intent() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending repos",
            highlight=None,
            snapshot=PageSnapshot(url="https://github.com/trending", title="trending"),
            curiosity_intents=(
                CuriosityIntent(kind="new_tab", url="https://arxiv.org", label="recent papers"),
            ),
        )
    )
    new_tab_cues = [c for c in plan.cues if c.cue.op == "new_tab"]
    assert len(new_tab_cues) == 1
    assert new_tab_cues[0].cue.target == "https://arxiv.org"
    assert "new tab" in plan.narration.lower()
    assert "recent papers" in plan.narration


def test_director_compiles_back_intent() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="repos",
            snapshot=PageSnapshot(url="https://github.com/trending", title="trending"),
            curiosity_intents=(CuriosityIntent(kind="back"),),
        )
    )
    back_cues = [c for c in plan.cues if c.cue.op == "back"]
    assert len(back_cues) == 1
    assert "click back" in plan.narration.lower()


def test_director_compiles_switch_tab_intent_with_url_target() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="repos",
            snapshot=PageSnapshot(url="https://github.com/trending", title="trending"),
            curiosity_intents=(
                CuriosityIntent(kind="switch_tab", tab_target="arxiv.org", label="the arxiv tab"),
            ),
        )
    )
    switch_cues = [c for c in plan.cues if c.cue.op == "switch_tab"]
    assert len(switch_cues) == 1
    assert switch_cues[0].cue.value == "arxiv.org"
    assert "arxiv tab" in plan.narration


def test_director_ignores_unknown_curiosity_kind() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="repos",
            snapshot=PageSnapshot(url="https://github.com/trending", title="trending"),
            curiosity_intents=(CuriosityIntent(kind="teleport"),),
        )
    )
    # No curiosity cue emitted; base navigate is still there.
    extra_ops = [c.cue.op for c in plan.cues if c.cue.op in {"back", "forward", "new_tab", "switch_tab"}]
    assert extra_ops == []


def test_planner_parses_curiosity_intents_from_json() -> None:
    raw = json.dumps({
        "url": "https://github.com/trending",
        "topic": "trending",
        "curiosity_intents": [
            {"kind": "new_tab", "url": "https://arxiv.org", "label": "arxiv"},
            {"kind": "back"},
        ],
    })
    page = PageSnapshot(url="https://github.com/trending")
    request = parse_scene_request(raw, page=page)
    assert len(request.curiosity_intents) == 2
    assert request.curiosity_intents[0].kind == "new_tab"
    assert request.curiosity_intents[0].url == "https://arxiv.org"
    assert request.curiosity_intents[1].kind == "back"


def test_planner_rejects_bad_curiosity_kind() -> None:
    raw = json.dumps({
        "url": "https://github.com/trending",
        "topic": "trending",
        "curiosity_intents": [{"kind": "teleport"}],
    })
    page = PageSnapshot(url="https://github.com/trending")
    with pytest.raises(ScenePlannerError):
        parse_scene_request(raw, page=page)


def test_planner_rejects_curiosity_intents_not_a_list() -> None:
    raw = json.dumps({
        "url": "https://github.com/trending",
        "topic": "trending",
        "curiosity_intents": "back please",
    })
    page = PageSnapshot(url="https://github.com/trending")
    with pytest.raises(ScenePlannerError):
        parse_scene_request(raw, page=page)
