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


def test_authored_scene_bad_anchor_falls_back_to_first_words() -> None:
    director = BrowserDirector()
    shot = AuthoredShot(
        narration="[curious] The abstract says the model drops recurrence entirely.",
        cue=BrowserCue(op="highlight", target="text=Attention"),
        anchor="dispensing with recurrence",
    )
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://arxiv.org/abs/1706.03762",
            topic="attention",
            snapshot=_green_snapshot("https://arxiv.org/abs/1706.03762"),
            authored_shots=(shot,),
        )
    )
    assert plan.cues[0].anchor == "The abstract says the model"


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


def test_authored_scene_rejects_empty_highlight_target() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="highlight cue requires target"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="trending",
                snapshot=_green_snapshot(),
                authored_shots=(
                    AuthoredShot(
                        narration="Highlighting the empty thing.",
                        cue=BrowserCue(op="highlight"),
                    ),
                ),
            )
        )


def test_authored_scene_rejects_long_unstructured_highlight_target() -> None:
    """Under 3d-4, an unstructured bare-phrase target is rejected by
    the selector-shape gate (which fires BEFORE the long-target check).
    Either rejection path is acceptable — the contract is "bad target
    refused before the avatar speaks." Selector-shape carries the
    sharper repair message ("use element:N…") so it's the right gate
    to fire first."""
    director = BrowserDirector()
    target = " ".join([
        "element is Visible",
        "element is Stable, as in not animating or completed animation",
        "element Receives Events, as in not obscured by other elements",
        "element is Enabled",
    ])
    with pytest.raises(BrowserSceneError, match="not a well-formed selector"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://playwright.dev/docs/actionability",
                topic="actionability",
                snapshot=PageSnapshot(url="https://playwright.dev/docs/actionability"),
                authored_shots=(
                    AuthoredShot(
                        narration="This stitched viewport line is not a stable selector.",
                        cue=BrowserCue(op="highlight", target=target),
                    ),
                ),
            )
        )


def test_authored_scene_rejects_actions_after_explicit_page_handoff() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="must be the final shot"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://example.com",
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


def test_authored_scene_rejects_direct_pdf_navigation() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="PDF-like URL"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://arxiv.org/abs/1706.03762",
                topic="attention",
                snapshot=PageSnapshot(url="https://arxiv.org/abs/1706.03762"),
                authored_shots=(
                    AuthoredShot(
                        narration="I am opening the paper PDF now.",
                        cue=BrowserCue(op="navigate", target="https://arxiv.org/pdf/1706.03762"),
                    ),
                ),
            )
        )


def test_authored_scene_rejects_pdf_new_tab() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="PDF-like URL"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://arxiv.org/abs/1706.03762",
                topic="attention",
                snapshot=PageSnapshot(url="https://arxiv.org/abs/1706.03762"),
                authored_shots=(
                    AuthoredShot(
                        narration="I am opening the paper PDF in a new tab now.",
                        cue=BrowserCue(op="new_tab", target="https://arxiv.org/pdf/1706.03762"),
                    ),
                ),
            )
        )


def test_authored_scene_uses_observed_snapshot_url_for_handoff_detection() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="must be the final shot"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://en.wikipedia.org/wiki/Software_testing",
                topic="software testing",
                snapshot=PageSnapshot(url="https://en.wikipedia.org/wiki/Test_pyramid"),
                authored_shots=(
                    AuthoredShot(
                        narration="We are pivoting to the Software Testing article now.",
                        cue=BrowserCue(op="navigate", target="https://en.wikipedia.org/wiki/Software_testing"),
                        anchor="Software Testing",
                    ),
                    AuthoredShot(
                        narration="Now I will highlight the new article title.",
                        cue=BrowserCue(op="highlight", target="Software testing"),
                        anchor="article title",
                    ),
                ),
            )
        )


def test_authored_scene_allows_same_page_navigate_before_followup_action() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=PageSnapshot(url="https://github.com/trending"),
            authored_shots=(
                AuthoredShot(
                    narration="We are already on trending, so I am refreshing the same page.",
                    cue=BrowserCue(op="navigate", target="https://github.com/trending/"),
                ),
                AuthoredShot(
                    narration="Now I am highlighting the repo claim with actual evidence.",
                    cue=BrowserCue(op="highlight", target="text=repo claim"),
                ),
            ),
        )
    )

    assert [c.cue.op for c in plan.cues] == ["navigate", "highlight"]


def test_authored_scene_rejects_offscreen_text_target_when_snapshot_has_elements() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="not visible"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="trending",
                snapshot=PageSnapshot(
                    url="https://github.com/trending",
                    viewport_elements=(
                        {
                            "index": 1,
                            "selector": "text=README.md",
                            "text": "README.md",
                            "affordances": ["read"],
                        },
                    ),
                ),
                authored_shots=(
                    AuthoredShot(
                        narration="The invisible target would fail later, so the director should reject it now.",
                        cue=BrowserCue(op="highlight", target="text=clangd-lsp"),
                    ),
                ),
            )
        )


def test_authored_scene_allows_visible_text_target_when_snapshot_has_elements() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=PageSnapshot(
                url="https://github.com/trending",
                viewport_elements=(
                    {
                        "index": 1,
                        "selector": "text=README.md",
                        "text": "README.md",
                        "affordances": ["read"],
                    },
                ),
            ),
            authored_shots=(
                AuthoredShot(
                    narration="README dot md is visible, so this highlight has an actual box to hit.",
                    cue=BrowserCue(op="highlight", target="text=README.md"),
                ),
            ),
        )
    )

    assert plan.cues[0].cue.target == "text=README.md"


def test_authored_scene_resolves_element_index_targets_from_snapshot() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=PageSnapshot(
                url="https://github.com/trending",
                viewport_elements=(
                    {"index": 4, "selector": "css=#top-repo", "text": "top repo", "affordances": ["click"]},
                ),
            ),
            authored_shots=(
                AuthoredShot(
                    narration="This top repo button is the clean visible handoff.",
                    cue=BrowserCue(op="click", target="element:4"),
                ),
            ),
        )
    )

    assert plan.cues[0].cue.target == "css=#top-repo"


def test_authored_scene_rejects_missing_element_index_targets() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="not present"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="trending",
                snapshot=PageSnapshot(url="https://github.com/trending", viewport_elements=()),
                authored_shots=(
                    AuthoredShot(
                        narration="Clicking the ghost element would be a bad time.",
                        cue=BrowserCue(op="click", target="element:99"),
                    ),
                ),
            )
        )


def test_authored_scene_rejects_navigation_click_before_later_shot() -> None:
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="must be the final shot"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/trending",
                topic="trending",
                snapshot=PageSnapshot(
                    url="https://github.com/trending",
                    viewport_elements=(
                        {
                            "index": 4,
                            "selector": "text=CLAUDE.md",
                            "text": "CLAUDE.md",
                            "affordances": ["click", "navigate"],
                            "href": "https://github.com/example/repo/blob/main/CLAUDE.md",
                        },
                    ),
                ),
                authored_shots=(
                    AuthoredShot(
                        narration="Let's crack open CLAUDE.md and inspect it.",
                        cue=BrowserCue(op="click", target="element:4"),
                    ),
                    AuthoredShot(
                        narration="Now I will scroll the new file, which has not been observed yet.",
                        cue=BrowserCue(op="scroll", value="down"),
                    ),
                ),
            )
        )


def test_authored_scene_allows_final_navigation_click_handoff() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="trending",
            snapshot=PageSnapshot(
                url="https://github.com/trending",
                viewport_elements=(
                    {
                        "index": 4,
                        "selector": "text=CLAUDE.md",
                        "text": "CLAUDE.md",
                        "affordances": ["click", "navigate"],
                        "href": "https://github.com/example/repo/blob/main/CLAUDE.md",
                    },
                ),
            ),
            authored_shots=(
                AuthoredShot(
                    narration="Let's crack open CLAUDE.md and let the next pass inspect the receipts.",
                    cue=BrowserCue(op="click", target="element:4"),
                ),
            ),
        )
    )

    assert plan.cues[0].cue.target == "text=CLAUDE.md"


def test_authored_scene_rejects_direct_navigate_when_visible_link_exists() -> None:
    """Visible-link-over-navigate gate. Uses a non-README target so
    the README-on-root rewrite (3d-3) doesn't fire first — the gate
    under test is specifically the visible-link rule, not the README
    inline-rendering rule. The two have an explicit ordering: README
    fires first when applicable, then visible-link. See
    `test_authored_scene_rejects_navigate_when_readme_blob_of_current_repo`
    for the README-on-root path."""
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="use a click cue"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/example/repo",
                topic="docs first",
                snapshot=PageSnapshot(
                    url="https://github.com/example/repo",
                    viewport_elements=(
                        {
                            "index": 7,
                            "selector": "text=docs",
                            "text": "docs",
                            "affordances": ["click", "navigate"],
                            "href": "https://github.com/example/repo/tree/main/docs",
                        },
                    ),
                ),
                authored_shots=(
                    AuthoredShot(
                        narration="The docs folder is visible, so I should click the receipt instead of teleporting.",
                        cue=BrowserCue(op="navigate", target="https://github.com/example/repo/tree/main/docs"),
                    ),
                ),
            )
        )


def test_authored_scene_allows_final_navigation_handoff() -> None:
    director = BrowserDirector()
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/trending",
            topic="comparing",
            snapshot=PageSnapshot(url="https://github.com/trending"),
            authored_shots=(
                AuthoredShot(
                    narration="This trending list is getting repetitive, so I am opening the GitHub docs next.",
                    cue=BrowserCue(op="navigate", target="https://docs.github.com"),
                ),
            ),
        )
    )
    assert [c.cue.op for c in plan.cues] == ["navigate"]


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


# ─── Diff C — scroll_to_anchor + repo_map ───────────────────────────────────

def _repo_snapshot_with_anchors() -> PageSnapshot:
    from showrunner.browser_director import RepoAnchor, RepoMap
    return PageSnapshot(
        url="https://github.com/Lum1104/Understand-Anything",
        title="Lum1104/Understand-Anything",
        visible_text="Graphs that teach > graphs that impress",
        repo_map=RepoMap(
            owner="Lum1104",
            name="Understand-Anything",
            about="Graphs that teach, not graphs that impress.",
            homepage_url=None,
            anchors=(
                RepoAnchor(
                    id="about-description",
                    kind="about_description",
                    label="Graphs that teach",
                    selector="css=div.f4.my-3",
                ),
                RepoAnchor(
                    id="readme-heading-01",
                    kind="readme_heading",
                    label="Installation",
                    selector="text=Installation",
                ),
                RepoAnchor(
                    id="readme-heading-02",
                    kind="readme_heading",
                    label="Quickstart",
                    selector="text=Quickstart",
                ),
            ),
        ),
    )


def test_scroll_to_anchor_accepts_known_anchor_id_and_rewrites_value_to_selector() -> None:
    """Director resolves the LLM-supplied anchor id against the snapshot's
    repo_map and rewrites cue.value to the anchor's selector. The executor
    will use cue.value to find the element in the LIVE DOM at fire time;
    no x/y coordinates are frozen at planning time."""
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Let me scroll to the install section to check the receipts.",
            cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-01"),
        ),
    )
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/Lum1104/Understand-Anything",
            topic="install path check",
            snapshot=_repo_snapshot_with_anchors(),
            authored_shots=shots,
        )
    )
    cue = plan.cues[0].cue
    assert cue.op == "scroll_to_anchor"
    assert cue.target == "readme-heading-01"  # id preserved for diagnostics
    assert cue.value == "text=Installation"  # selector rewritten for executor


def test_scroll_to_anchor_rejects_unknown_anchor_id() -> None:
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Scrolling to the made-up section to check.",
            cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-99"),
        ),
    )
    with pytest.raises(BrowserSceneError, match="not in repo_map.anchors"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/Lum1104/Understand-Anything",
                topic="bad anchor",
                snapshot=_repo_snapshot_with_anchors(),
                authored_shots=shots,
            )
        )


def test_scroll_to_anchor_rejects_when_snapshot_has_no_repo_map() -> None:
    """scroll_to_anchor only makes sense on a page that has a repo_map.
    On non-GitHub pages, the LLM should pick a different op."""
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Scrolling to the install section.",
            cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-01"),
        ),
    )
    with pytest.raises(BrowserSceneError, match="no repo_map"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://example.com/article",
                topic="non-github page",
                snapshot=PageSnapshot(url="https://example.com/article"),
                authored_shots=shots,
            )
        )


def test_scroll_to_anchor_treated_as_final_visual_cue() -> None:
    """scroll_to_anchor mutates the viewport like a regular scroll, so it
    must be the LAST visual cue in a scene. Only wait/wander may follow."""
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Scrolling to the install section.",
            cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-01"),
        ),
        AuthoredShot(
            narration="Now highlighting the command.",
            cue=BrowserCue(op="highlight", target="text=npm install"),
        ),
    )
    with pytest.raises(BrowserSceneError, match="not allowed after a scroll"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/Lum1104/Understand-Anything",
                topic="bad scroll then highlight",
                snapshot=_repo_snapshot_with_anchors(),
                authored_shots=shots,
            )
        )


def test_scroll_to_anchor_allows_wait_to_follow() -> None:
    """A scroll-then-wait sequence is fine — wait doesn't touch element
    geometry, so it can settle on the new viewport without snap-back."""
    director = BrowserDirector()
    shots = (
        AuthoredShot(
            narration="Scrolling to the install section to read it.",
            cue=BrowserCue(op="scroll_to_anchor", target="readme-heading-01"),
        ),
        AuthoredShot(
            narration="Cursor drifts while the page settles into the new viewport.",
            cue=BrowserCue(op="wander"),
        ),
    )
    plan = director.build_scene(
        BrowserSceneRequest(
            url="https://github.com/Lum1104/Understand-Anything",
            topic="scroll then wander",
            snapshot=_repo_snapshot_with_anchors(),
            authored_shots=shots,
        )
    )
    # 3e: `wander` replaces `wait` as the post-scroll safe op. `wait`
    # was removed because it had no visible effect on camera, leaving
    # the cursor frozen mid-scene. `wander` is light cursor drift
    # while the page settles — the natural human-reading micro-motion.
    assert [c.cue.op for c in plan.cues] == ["scroll_to_anchor", "wander"]


def test_authored_scene_rejects_literal_text_navigation_click() -> None:
    """The rule's real purpose: a literal `click text=README.md` the LLM
    typed (matching a visible nav link) is rejected — must use element:N
    or css=a[href]. element:N clicks (which resolve to text=) are NOT
    rejected by this rule (see the 3 handoff tests)."""
    director = BrowserDirector()
    with pytest.raises(BrowserSceneError, match="text_navigation_click_rejected"):
        director.build_scene(
            BrowserSceneRequest(
                url="https://github.com/foo/bar",
                topic="readme",
                snapshot=PageSnapshot(
                    url="https://github.com/foo/bar",
                    viewport_elements=(
                        {
                            "index": 1,
                            "selector": "text=README.md",
                            "text": "README.md",
                            "affordances": ["click", "navigate"],
                            "href": "https://github.com/foo/bar/blob/main/README.md",
                        },
                    ),
                ),
                authored_shots=(
                    AuthoredShot(
                        narration="Cracking open the README to read the pitch in long form here.",
                        cue=BrowserCue(op="click", target="text=README.md"),
                    ),
                ),
            )
        )
