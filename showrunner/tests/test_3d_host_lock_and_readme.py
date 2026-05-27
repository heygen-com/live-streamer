"""Tests for 3d: host lock + README-on-root rewrite + selector-shape gate
+ scout-path gates (autonomous_loop side).

Covers the two surfaces the user flagged:
- DirectorPolicy.locked_hosts (rejects non-locked navigate/new_tab/google_search)
- README-on-root detection (rejects /blob/.../README.md when on the repo root)
- Selector-shape gate (rejects bare-phrase targets for highlight/point/click/type)
- autonomous_loop scout-path gates: README-on-root rewrite → host-lock → visible-link
- _build_scout_handoff_scene visible-link rewrite (navigate → click on element:N)
"""

from __future__ import annotations

import pytest

from showrunner.autonomous_loop import (
    _build_scout_handoff_scene,
    _normalize_url_for_match,
    _visible_link_target_for_url,
)
from showrunner.browser_director import (
    AuthoredShot,
    BrowserDirector,
    BrowserSceneError,
    BrowserSceneRequest,
    DirectorPolicy,
    PageSnapshot,
    _is_readme_blob_of_current_repo,
    _is_well_formed_selector,
    host_matches_set,
)
from showrunner.cues import BrowserCue


# ─── host_matches_set ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url, hosts, expected",
    [
        ("https://github.com/x/y", frozenset({"github.com"}), True),
        ("https://sub.github.com/", frozenset({"github.com"}), True),
        ("https://github.com.evil.example", frozenset({"github.com"}), False),
        ("https://example.com/", frozenset({"github.com"}), False),
        ("https://x/y", frozenset({"github.com"}), False),
        ("https://github.com/", frozenset(), False),  # empty set = no match
        ("notaurl", frozenset({"github.com"}), False),
    ],
)
def test_host_matches_set(url, hosts, expected) -> None:
    assert host_matches_set(url, hosts) is expected


# ─── DirectorPolicy.locked_hosts ─────────────────────────────────────


def _scene_with_navigate(target: str, *, current_url: str = "https://github.com/foo/bar") -> BrowserSceneRequest:
    snapshot = PageSnapshot(url=current_url, title="x")
    return BrowserSceneRequest(
        url=target,
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Heading over to the next page now to see if the install path actually "
                    "lives there or if the author hid it three scrolls below the hero section."
                ),
                cue=BrowserCue(op="navigate", target=target),
                anchor="Heading over",
            ),
        ),
    )


def test_director_rejects_navigate_outside_host_lock() -> None:
    director = BrowserDirector(policy=DirectorPolicy(locked_hosts=frozenset({"github.com"})))
    request = _scene_with_navigate("https://understand-anything.com/demo/")
    with pytest.raises(BrowserSceneError, match="outside the active host lock"):
        director.build_scene(request)


def test_director_accepts_navigate_within_host_lock() -> None:
    director = BrowserDirector(policy=DirectorPolicy(locked_hosts=frozenset({"github.com"})))
    # Use a URL that's actually a valid navigate target, not the same as current page.
    request = _scene_with_navigate(
        "https://github.com/other/repo",
        current_url="https://github.com/foo/bar",
    )
    plan = director.build_scene(request)
    assert plan.cues


def test_director_accepts_subdomain_under_host_lock() -> None:
    director = BrowserDirector(policy=DirectorPolicy(locked_hosts=frozenset({"github.com"})))
    request = _scene_with_navigate("https://docs.github.com/get-started")
    plan = director.build_scene(request)
    assert plan.cues


def test_director_empty_host_lock_allows_anything() -> None:
    """Default policy has empty locked_hosts → no constraint applied."""
    director = BrowserDirector()
    request = _scene_with_navigate("https://example.com/")
    plan = director.build_scene(request)
    assert plan.cues


def test_director_rejects_google_search_outside_lock() -> None:
    """google_search opens on google.com; if google.com isn't locked, reject."""
    director = BrowserDirector(policy=DirectorPolicy(locked_hosts=frozenset({"github.com"})))
    snapshot = PageSnapshot(url="https://github.com/foo/bar")
    request = BrowserSceneRequest(
        url="https://github.com/foo/bar",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Let me google this term real quick to see what the official documentation "
                    "has to say about it before I rate the README's accuracy here on stream."
                ),
                cue=BrowserCue(op="google_search", value="claude code"),
                anchor="google this term",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="outside the active host lock"):
        director.build_scene(request)


# ─── README-on-root detection (helper) ───────────────────────────────


@pytest.mark.parametrize(
    "current, target, expected",
    [
        ("https://github.com/foo/bar", "https://github.com/foo/bar/blob/main/README.md", True),
        ("https://github.com/foo/bar/", "https://github.com/foo/bar/blob/master/README.md", True),
        ("https://github.com/foo/bar", "https://github.com/foo/bar/blob/dev/README.rst", True),
        ("https://github.com/foo/bar", "https://github.com/foo/bar/blob/main/Readme.md", True),  # case-insensitive
        ("https://github.com/foo/bar", "https://github.com/foo/bar/blob/main/CONTRIBUTING.md", False),
        ("https://github.com/foo/bar", "https://github.com/other/bar/blob/main/README.md", False),  # different repo
        ("https://github.com/foo/bar/tree/main", "https://github.com/foo/bar/blob/main/README.md", False),  # current not root
        ("https://docs.github.com", "https://github.com/foo/bar/blob/main/README.md", False),
        ("", "https://github.com/foo/bar/blob/main/README.md", False),
        ("https://github.com/foo/bar", "", False),
    ],
)
def test_is_readme_blob_of_current_repo(current, target, expected) -> None:
    assert _is_readme_blob_of_current_repo(current, target) is expected


# ─── Director rejects README blob from primary planner ──────────────


def test_director_rejects_navigate_to_readme_blob_of_current_repo() -> None:
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/foo/bar/blob/main/README.md",
        current_url="https://github.com/foo/bar",
    )
    with pytest.raises(BrowserSceneError, match="README blob of the current repo"):
        director.build_scene(request)


def test_director_allows_navigate_to_readme_blob_of_different_repo() -> None:
    """Compare-against-another-repo's-README is a legitimate handoff."""
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/other/repo/blob/main/README.md",
        current_url="https://github.com/foo/bar",
    )
    plan = director.build_scene(request)
    assert plan.cues


def test_director_allows_navigate_to_readme_blob_from_non_repo_root() -> None:
    """If current page is not the repo root, navigating to the README blob
    is fine (e.g., from a deep sub-page back to the README)."""
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/foo/bar/blob/main/README.md",
        current_url="https://github.com/foo/bar/issues",
    )
    plan = director.build_scene(request)
    assert plan.cues


# ─── Roast Mode: direct_navigate_rejected (file/subtree teleports) ────


def test_director_rejects_navigate_into_current_repo_subdir() -> None:
    """Roast Mode: direct navigate into a /tree/ subdir of the current
    repo is an off-window teleport — the avatar should click the visible
    folder row instead."""
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/foo/bar/tree/main/src/plugins",
        current_url="https://github.com/foo/bar",
    )
    with pytest.raises(BrowserSceneError, match="direct_navigate_rejected"):
        director.build_scene(request)


def test_director_rejects_navigate_into_current_repo_file() -> None:
    """Roast Mode: direct navigate into a /blob/ file (install.sh) of the
    current repo is rejected — click the visible row or stay in README."""
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/foo/bar/blob/main/install.sh",
        current_url="https://github.com/foo/bar",
    )
    with pytest.raises(BrowserSceneError, match="direct_navigate_rejected"):
        director.build_scene(request)


def test_director_allows_navigate_to_other_repo_root() -> None:
    """The ban is scoped to the CURRENT repo's files. A scout handoff that
    navigates to a DIFFERENT repo's root is unaffected."""
    director = BrowserDirector()
    request = _scene_with_navigate(
        "https://github.com/other/project",
        current_url="https://github.com/foo/bar",
    )
    plan = director.build_scene(request)
    assert plan.cues


# ─── Roast Mode: ambiguous_repo_name_target_rejected ──────────────────


def test_director_rejects_bare_repo_name_click_target() -> None:
    """`text=<repo name>` is ambiguous (breadcrumb, title, links all
    match). The director rejects it; the host should use `back` or a
    stable selector."""
    director = BrowserDirector()
    snapshot = PageSnapshot(url="https://github.com/foo/Understand-Anything", title="x")
    request = BrowserSceneRequest(
        url="https://github.com/foo/Understand-Anything",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "Back to the repo root to see the README pitch one more time before the "
                    "verdict lands on this whole over-marketed knowledge-graph situation here."
                ),
                cue=BrowserCue(op="click", target="text=Understand-Anything"),
                anchor="repo root",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="ambiguous_repo_name_target_rejected"):
        director.build_scene(request)


# ─── Selector-shape gate ────────────────────────────────────────────


@pytest.mark.parametrize(
    "target, expected",
    [
        ("element:5", True),
        ("element:42", True),
        ("text=Install", True),
        ("text=Quick Start", True),
        ("css=#readme", True),
        ("css=button.primary", True),
        ("role=link[name='README']", True),
        ("Graphs that teach > graphs that impress", False),  # bare phrase
        ("Install the plugin", False),
        ("", False),
        (None, False),
        ("README.md", False),  # bare word
        ("  ", False),  # whitespace
    ],
)
def test_is_well_formed_selector(target, expected) -> None:
    assert _is_well_formed_selector(target) is expected


def test_director_rejects_bare_phrase_target_for_highlight() -> None:
    director = BrowserDirector()
    snapshot = PageSnapshot(url="https://github.com/foo/bar")
    request = BrowserSceneRequest(
        url="https://github.com/foo/bar",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "The pitch on this page reads more like a manifesto than a product, and the "
                    "headline alone deserves a careful highlight before any verdict gets rendered."
                ),
                cue=BrowserCue(op="highlight", target="Graphs that teach > graphs that impress"),
                anchor="careful highlight",
            ),
        ),
    )
    with pytest.raises(BrowserSceneError, match="not a well-formed selector"):
        director.build_scene(request)


def test_director_accepts_text_prefix_target_for_highlight() -> None:
    director = BrowserDirector()
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 1, "text": "Graphs that teach", "selector": "text=Graphs that teach", "affordances": ["read"]},
        ),
    )
    request = BrowserSceneRequest(
        url="https://github.com/foo/bar",
        topic="x",
        source_label="x",
        snapshot=snapshot,
        authored_shots=(
            AuthoredShot(
                narration=(
                    "The pitch lives in three words and we should let those words breathe "
                    "before any verdict — that is exactly what the highlight is doing now today."
                ),
                cue=BrowserCue(op="highlight", target="text=Graphs that teach"),
                anchor="exactly what the highlight",
            ),
        ),
    )
    plan = director.build_scene(request)
    assert plan.cues


# ─── _normalize_url_for_match + _visible_link_target_for_url ────────


@pytest.mark.parametrize(
    "a, b, expected_same",
    [
        ("https://github.com/foo/bar", "http://github.com/foo/bar", True),
        ("https://github.com/foo/bar/", "https://github.com/foo/bar", True),
        ("HTTPS://GitHub.com/foo/bar", "https://github.com/foo/bar", True),
        ("https://github.com/foo/bar", "https://github.com/foo/baz", False),
    ],
)
def test_normalize_url_for_match(a, b, expected_same) -> None:
    assert (_normalize_url_for_match(a) == _normalize_url_for_match(b)) is expected_same


def test_visible_link_target_returns_matching_element() -> None:
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 5, "text": "docs", "affordances": ["click", "navigate"],
             "href": "https://github.com/foo/bar/tree/main/docs"},
        ),
    )
    elem = _visible_link_target_for_url("https://github.com/foo/bar/tree/main/docs", snapshot)
    assert elem is not None
    assert elem["index"] == 5


def test_visible_link_target_returns_none_when_no_match() -> None:
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 5, "text": "Star", "affordances": ["click"], "href": None},
        ),
    )
    assert _visible_link_target_for_url("https://github.com/foo/bar/tree/main/docs", snapshot) is None


def test_visible_link_target_requires_click_or_navigate_affordance() -> None:
    """A read-only paragraph with the URL in its href shouldn't qualify."""
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 5, "text": "URL", "affordances": ["read"], "href": "https://github.com/foo/bar/tree/main/docs"},
        ),
    )
    assert _visible_link_target_for_url("https://github.com/foo/bar/tree/main/docs", snapshot) is None


# ─── _build_scout_handoff_scene visible-link rewrite ────────────────


def test_scout_handoff_rewrites_navigate_to_click_when_link_visible() -> None:
    """3d-2: scout-handoff's navigate cue gets rewritten to a click when
    the target URL is already visible as a clickable link on the current
    page. The user's frustration was that scout kept navigating to
    /blob/.../README.md when README.md was right there in the file tree —
    this gate redirects to a visible click.

    Target shape (post-2026-05-26): an href-based CSS selector, NOT
    element:N. element:N is snapshot-time and drifts between scout time
    and click time (live regression: scout picked Lum1104 at element:3,
    but by click time element:3 resolved to a different repo). The
    href selector re-resolves against live DOM at click time, immune
    to viewport reflow."""
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 7, "text": "examples", "affordances": ["click", "navigate"],
             "href": "https://github.com/foo/bar/tree/main/examples"},
        ),
    )
    result = _build_scout_handoff_scene(
        current_page=snapshot,
        target_url="https://github.com/foo/bar/tree/main/examples",
        topic="examples folder",
        fallback_url="https://docs.github.com",
        source_label="scout",
        raw_response="",
        variant_index=0,
    )
    cue = result.plan.cues[0].cue
    assert cue.op == "click", f"expected click rewrite; got {cue.op}"
    # Path-based ends-with selector. CSS attribute matchers compare
    # against the LITERAL href attribute; GitHub emits relative hrefs
    # ('/foo/bar/...') so exact-absolute matching fails. The $= form
    # matches both relative and absolute, verified live against trending.
    assert cue.target == 'css=a[href$="/foo/bar/tree/main/examples"]'


def test_scout_handoff_keeps_navigate_when_link_not_visible() -> None:
    """No visible link to target → keep the original navigate cue."""
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 7, "text": "Star", "affordances": ["click"], "href": None},
        ),
    )
    result = _build_scout_handoff_scene(
        current_page=snapshot,
        target_url="https://github.com/other/repo",
        topic="another repo",
        fallback_url="https://docs.github.com",
        source_label="scout",
        raw_response="",
        variant_index=0,
    )
    cue = result.plan.cues[0].cue
    assert cue.op == "navigate"
    assert cue.target == "https://github.com/other/repo"


def test_scout_handoff_keeps_navigate_when_visible_link_has_no_click_affordance() -> None:
    """A read-only element (paragraph with the URL) doesn't qualify."""
    snapshot = PageSnapshot(
        url="https://github.com/foo/bar",
        viewport_elements=(
            {"index": 9, "text": "URL", "affordances": ["read"],
             "href": "https://github.com/foo/bar/tree/main/examples"},
        ),
    )
    result = _build_scout_handoff_scene(
        current_page=snapshot,
        target_url="https://github.com/foo/bar/tree/main/examples",
        topic="examples",
        fallback_url="https://docs.github.com",
        source_label="scout",
        raw_response="",
        variant_index=0,
    )
    assert result.plan.cues[0].cue.op == "navigate"
