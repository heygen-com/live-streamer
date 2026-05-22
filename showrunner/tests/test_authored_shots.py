"""Unit tests for D1: LLM-authored multi-step scenes."""

from __future__ import annotations

import json

import pytest

from showrunner.browser_director import (
    AuthoredShot,
    BrowserDirector,
    BrowserSceneError,
    BrowserSceneRequest,
    PageSnapshot,
)
from showrunner.cues import BrowserCue
from showrunner.llm_scene_planner import (
    ScenePlannerError,
    parse_scene_request,
)


def _green_snapshot(url: str = "https://github.com/trending") -> PageSnapshot:
    return PageSnapshot(url=url, title="trending", visible_text="hello world")


def test_authored_scene_joins_shot_narrations_and_compiles_cues() -> None:
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Quartz signal vector. Let me click into the top repo.",
            cue=BrowserCue(op="click", target="text=Read more"),
        ),
        AuthoredShot(
            narration="The README has a benchmark chart worth checking.",
            cue=BrowserCue(op="highlight", target="css=img[alt*='bench']"),
        ),
        AuthoredShot(
            narration="And I'll scroll down to find the install snippet.",
            cue=BrowserCue(op="scroll", value="down"),
        ),
    )
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=_green_snapshot(),
            authored_shots=shots,
        )
    )
    assert "Quartz signal vector" in plan.narration
    assert "benchmark chart" in plan.narration
    assert "install snippet" in plan.narration
    ops = [c.cue.op for c in plan.cues]
    assert ops == ["click", "highlight", "scroll"]


def test_authored_scene_anchor_defaults_to_first_words() -> None:
    director = BrowserDirector()
    shot = AuthoredShot(
        narration="Just scrolling down to the install section now.",
        cue=BrowserCue(op="scroll", value="down"),
    )
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=_green_snapshot(),
            authored_shots=(shot,),
        )
    )
    assert plan.cues[0].anchor == "Just scrolling down to the"


def test_authored_scene_rejects_click_on_yellow_tier_page() -> None:
    director = BrowserDirector()
    yellow_url = "https://random-blog.example.com/post/1"
    with pytest.raises(BrowserSceneError) as exc:
        director.build_scene(
            BrowserSceneRequest(
                url=yellow_url,
                topic="random blog",
                snapshot=PageSnapshot(url=yellow_url),
                authored_shots=(
                    AuthoredShot(
                        narration="Let me click the share button on this page.",
                        cue=BrowserCue(op="click", target="text=Share"),
                    ),
                ),
            )
        )
    assert "GREEN-tier" in str(exc.value)


def test_authored_scene_allows_navigate_then_click_on_green_destination() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://example.com",  # YELLOW; the LLM's first cue navigates away
            topic="comparing",
            snapshot=PageSnapshot(url="https://example.com"),
            authored_shots=(
                AuthoredShot(
                    narration="Heading over to github trending to see today's top.",
                    cue=BrowserCue(op="navigate", target="https://github.com/trending"),
                ),
                AuthoredShot(
                    narration="And clicking the very first project for a closer look.",
                    cue=BrowserCue(op="click", target="text=fastapi"),
                ),
            ),
        )
    )
    ops = [c.cue.op for c in plan.cues]
    assert ops == ["navigate", "click"]


def test_authored_scene_rejects_navigate_to_red_domain() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="login attempt",
                snapshot=_green_snapshot(),
                authored_shots=(
                    AuthoredShot(
                        narration="Heading over to login now.",
                        cue=BrowserCue(op="navigate", target="https://accounts.google.com/signin"),
                    ),
                ),
            )
        )


def test_narration_content_filter_blocks_avatar_login_intent() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError) as exc:
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="login",
                snapshot=_green_snapshot(),
                authored_shots=(
                    AuthoredShot(
                        narration="Quick detour first. Let me log in to GitHub real fast.",
                        cue=BrowserCue(op="click", target="text=anything"),
                    ),
                ),
            )
        )
    assert "banned avatar-action phrase" in str(exc.value)


def test_narration_content_filter_blocks_purchase_intent() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="shopping",
                snapshot=_green_snapshot(),
                authored_shots=(
                    AuthoredShot(
                        narration="I'll purchase this license real quick.",
                        cue=BrowserCue(op="click", target="text=Buy"),
                    ),
                ),
            )
        )


def test_narration_filter_allows_topical_mentions() -> None:
    """Saying 'password' in narration (e.g., reviewing a security article)
    is fine — the filter targets the avatar voicing INTENT to act, not
    topical mentions.
    """
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="password managers",
            snapshot=_green_snapshot(),
            authored_shots=(
                AuthoredShot(
                    narration="Skimming the password manager comparison table at the top.",
                    cue=BrowserCue(op="highlight", target="css=table"),
                ),
            ),
        )
    )
    assert "password manager comparison" in plan.narration


def test_planner_parses_authored_shots_from_json() -> None:
    raw = json.dumps({
        "url": "https://github.com/trending",
        "topic": "trending",
        "authored_shots": [
            {
                "narration": "Clicking into the first project now.",
                "cue": {"op": "click", "target": "text=fastapi"},
            },
            {
                "narration": "Highlighting the install section.",
                "cue": {"op": "highlight", "target": "css=#installation"},
            },
        ],
    })
    request = parse_scene_request(raw, page=_green_snapshot())
    assert len(request.authored_shots) == 2
    assert request.authored_shots[0].cue.op == "click"
    assert request.authored_shots[1].cue.op == "highlight"


def test_planner_rejects_authored_shot_with_invalid_cue() -> None:
    raw = json.dumps({
        "url": "https://github.com/trending",
        "topic": "trending",
        "authored_shots": [
            {"narration": "Going to teleport.", "cue": {"op": "teleport"}},
        ],
    })
    with pytest.raises(ScenePlannerError):
        parse_scene_request(raw, page=_green_snapshot())


def test_empty_authored_shots_falls_through_to_template_path() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            highlight="Top repo",
            snapshot=_green_snapshot(),
            authored_shots=(),  # explicit empty
        )
    )
    # Template path includes the topic in the rotated intro + the highlight
    # phrase. Don't pin to a specific intro variant (those rotate).
    assert "trending" in plan.narration.lower()
    assert "top repo" in plan.narration.lower()
    assert any("highlight Top repo" == c.anchor for c in plan.cues)
