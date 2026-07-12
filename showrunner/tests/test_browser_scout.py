import pytest

from showrunner.browser_scout import ScoutLimits, _clean_text, _limit_unique, _truncate, snapshot_page


class FakeLocator:
    def __init__(self, *, text: str = "", buttons: list[str] | None = None, fail: bool = False):
        self._text = text
        self._buttons = buttons or []
        self._fail = fail

    async def inner_text(self, timeout: int = 0) -> str:
        if self._fail:
            raise RuntimeError("body unavailable")
        return self._text

    async def evaluate_all(self, script: str, max_buttons: int):
        if self._fail:
            raise RuntimeError("buttons unavailable")
        return self._buttons[:max_buttons]


class FakePage:
    def __init__(self, *, body: str, buttons: list[str], fail: bool = False):
        self.url = "https://example.com/article"
        self._body = body
        self._buttons = buttons
        self._fail = fail

    async def title(self) -> str:
        return " Example   Title "

    def locator(self, selector: str) -> FakeLocator:
        if selector == "body":
            return FakeLocator(text=self._body, fail=self._fail)
        return FakeLocator(buttons=self._buttons, fail=self._fail)

    async def evaluate(self, script: str, *args):
        if self._fail:
            raise RuntimeError("viewport unavailable")
        if "role" in script and "selector" in script:
            return [
                {"role": "link", "text": "Repo title", "selector": "text=Repo title", "region": "top-left"},
                {"role": "button", "text": "Star", "selector": "role=button:Star", "region": "top-right"},
            ]
        if "pages_above" in script and "can_scroll_down" in script:
            return {
                "scroll_y": 720,
                "viewport_height": 800,
                "pixels_above": 720,
                "pixels_below": 1600,
                "pages_above": 0.9,
                "pages_below": 2.0,
                "vertical_percent": 31.0,
                "can_scroll_up": True,
                "can_scroll_down": True,
            }
        return "Viewport only text"


def test_clean_text_collapses_whitespace() -> None:
    assert _clean_text(" hello\n\n world\t ") == "hello world"


def test_truncate_adds_ellipsis_within_limit() -> None:
    assert _truncate("abcdef", 4) == "abc..."


def test_limit_unique_preserves_first_case_insensitive_match() -> None:
    assert _limit_unique(["Accept", "accept", "", "Reject"], 3) == ["Accept", "Reject"]


@pytest.mark.asyncio
async def test_snapshot_page_returns_compact_page_state() -> None:
    page = FakePage(body="Hello\nworld " * 100, buttons=["Accept all", "Accept all", "Reject all"])

    snapshot = await snapshot_page(page, ScoutLimits(max_text_chars=32, max_buttons=8))

    assert snapshot.url == "https://example.com/article"
    assert snapshot.title == "Example Title"
    assert snapshot.visible_text.endswith("...")
    assert snapshot.viewport_text == "Viewport only text"
    assert snapshot.viewport_elements == (
        {"role": "link", "text": "Repo title", "selector": "text=Repo title", "region": "top-left"},
        {"role": "button", "text": "Star", "selector": "role=button:Star", "region": "top-right"},
    )
    assert snapshot.visible_buttons == ("Accept all", "Reject all")
    assert snapshot.scroll_state["pages_below"] == 2.0
    assert snapshot.scroll_state["can_scroll_down"] is True


# ─── Phase 3a — richer GitHub repo_map extraction ────────────────────


class FakeGitHubPage:
    """Drives `_safe_repo_map` against a synthetic GitHub repo root.

    `evaluate(...)` routes by unique substring in the JS body:
      - `readme_root_selector` → returns the repo_map payload
      - `pages_above` / `role` / etc. → falls back to the other scout queries
    Locator calls return empty strings so the rest of the snapshot
    machinery doesn't crash; we only care about repo_map here.
    """

    def __init__(self, *, repo_payload: dict, url: str = "https://github.com/foo/bar") -> None:
        self.url = url
        self._repo_payload = repo_payload

    async def title(self) -> str:
        return "foo/bar"

    def locator(self, selector: str):
        # Return a no-op locator; everything else in the snapshot is
        # not under test in this case.
        class _NullLocator:
            async def inner_text(self, timeout: int = 0) -> str:
                return ""

            async def evaluate_all(self, script: str, max_buttons: int):
                return []
        return _NullLocator()

    async def evaluate(self, script: str, *args):
        if "readme_root_selector" in script:
            return self._repo_payload
        if "pages_above" in script:
            return {
                "scroll_y": 0, "viewport_height": 800,
                "pixels_above": 0, "pixels_below": 0,
                "pages_above": 0.0, "pages_below": 0.0,
                "vertical_percent": 0.0,
                "can_scroll_up": False, "can_scroll_down": False,
            }
        return ""


@pytest.mark.asyncio
async def test_repo_map_extracts_file_tree_and_derived_signals() -> None:
    """File-tree entries are surfaced; canonical docs/examples folder
    names flip the boolean flags; canonical package files are captured."""
    payload = {
        "about": "A graphs-that-teach codebase explainer",
        "homepage": "https://understand-anything.com",
        "readme_root_selector": "#readme",
        "headings": [
            {"label": "Installation", "tag": "h2", "selector": "css=#installation"},
        ],
        "file_tree": [
            {"name": "src", "kind": "dir"},
            {"name": "docs", "kind": "dir"},          # → has_docs_folder
            {"name": "examples", "kind": "dir"},      # → has_examples_folder
            {"name": "pyproject.toml", "kind": "file"},  # → package_files
            {"name": "uv.lock", "kind": "file"},         # → package_files
            {"name": "README.md", "kind": "file"},       # NOT a package file
        ],
        "activity": {
            "last_commit_text": "3 days ago",
            "open_issues_text": "47",
            "open_prs_text": "3",
            "releases_text": "12",
        },
    }
    page = FakeGitHubPage(repo_payload=payload)
    snap = await snapshot_page(page)
    rm = snap.repo_map
    assert rm is not None
    assert rm.owner == "foo"
    assert rm.name == "bar"
    # File-tree entries are recorded in order.
    assert [(e.name, e.kind) for e in rm.file_tree] == [
        ("src", "dir"),
        ("docs", "dir"),
        ("examples", "dir"),
        ("pyproject.toml", "file"),
        ("uv.lock", "file"),
        ("README.md", "file"),
    ]
    # Derived booleans.
    assert rm.has_docs_folder is True
    assert rm.has_examples_folder is True
    # Package files captured, README.md NOT included.
    assert set(rm.package_files) == {"pyproject.toml", "uv.lock"}
    # Activity captured.
    assert rm.activity is not None
    assert rm.activity.last_commit_text == "3 days ago"
    assert rm.activity.open_issues_text == "47"
    assert rm.activity.open_prs_text == "3"
    assert rm.activity.releases_text == "12"


@pytest.mark.asyncio
async def test_repo_map_handles_doc_singular_and_demos_plural() -> None:
    """Alternate folder spellings (doc / documentation / demos) still
    flip the right booleans."""
    payload = {
        "about": None,
        "homepage": None,
        "readme_root_selector": None,
        "headings": [],
        "file_tree": [
            {"name": "doc", "kind": "dir"},   # alternate docs spelling
            {"name": "demos", "kind": "dir"}, # alternate examples spelling
        ],
        "activity": {},
    }
    page = FakeGitHubPage(repo_payload=payload)
    snap = await snapshot_page(page)
    rm = snap.repo_map
    assert rm is not None
    assert rm.has_docs_folder is True
    assert rm.has_examples_folder is True


@pytest.mark.asyncio
async def test_repo_map_with_no_signals_returns_empty_richer_fields() -> None:
    """A bare repo (no file tree, no sidebar) still produces a valid
    RepoMap — richer fields just default to empty / None."""
    payload = {
        "about": None,
        "homepage": None,
        "readme_root_selector": None,
        "headings": [],
        "file_tree": [],
        "activity": {},
    }
    page = FakeGitHubPage(repo_payload=payload)
    snap = await snapshot_page(page)
    rm = snap.repo_map
    assert rm is not None
    assert rm.file_tree == ()
    assert rm.has_docs_folder is False
    assert rm.has_examples_folder is False
    assert rm.package_files == ()
    assert rm.activity is None  # all subfields empty → no activity block


@pytest.mark.asyncio
async def test_repo_map_skips_unknown_entries_safely() -> None:
    """Malformed file_tree entries (missing fields, weird kinds) are
    silently dropped; the rest of the map still builds."""
    payload = {
        "about": None,
        "homepage": None,
        "readme_root_selector": None,
        "headings": [],
        "file_tree": [
            {"name": "", "kind": "dir"},           # empty name → dropped
            {"name": "weird", "kind": "symlink"},  # unknown kind → dropped
            {"name": "valid", "kind": "file"},     # kept
        ],
        "activity": {},
    }
    page = FakeGitHubPage(repo_payload=payload)
    snap = await snapshot_page(page)
    rm = snap.repo_map
    assert rm is not None
    assert [(e.name, e.kind) for e in rm.file_tree] == [("valid", "file")]


@pytest.mark.asyncio
async def test_snapshot_page_tolerates_locator_failures() -> None:
    snapshot = await snapshot_page(FakePage(body="ignored", buttons=["Accept"], fail=True))

    assert snapshot.visible_text == ""
    assert snapshot.viewport_text == ""
    assert snapshot.viewport_elements == ()
    assert snapshot.scroll_state == {}
    assert snapshot.visible_buttons == ()


# ─── Project-homepage discrimination in _safe_viewport_elements ─────
#
# Live-run regression (2026-05-26 08:53). On a GitHub repo page the
# narration said "Homepage link is right there" and the LLM authored
# `click element:6` — which the director resolved to `text=Readme`
# (the README pseudo-link in the About sidebar footer), NOT the
# project's actual homepage URL. Root cause: the indexed visible
# elements list contained two competing candidates that both looked
# like "homepage":
#   - GitHub's top-left site logo (`<a aria-label="Homepage" href="https://github.com/">`)
#   - the project's About-sidebar homepage URL (e.g. `understand-anything.com`)
# …and the LLM could not match the narration against either cleanly.
#
# The _safe_viewport_elements JS now:
#   (a) re-labels the project homepage link to "Project homepage: <host>"
#       and boosts its score so it lands in the top-N
#   (b) down-ranks the site-logo "Homepage" so it stops competing
# These tests pin the JS source against accidental deletion.


def test_safe_viewport_elements_js_handles_project_homepage_link() -> None:
    """Pin the JS code that re-labels and boosts the project homepage
    link inside the About sidebar. Without these, the LLM has no
    unambiguous handle to click 'the homepage link' the narration
    refers to."""
    import inspect

    from showrunner import browser_scout

    src = inspect.getsource(browser_scout._safe_viewport_elements)
    assert "projectHomepageEl" in src, (
        "JS must pre-identify the project homepage link"
    )
    assert "BorderGrid-cell a[href][rel*=\\\"nofollow\\\"]" in src or "div.BorderGrid-cell" in src, (
        "JS must target the About-sidebar homepage link via the same selector "
        "the repo_map JS uses"
    )
    assert "Project homepage:" in src, (
        "JS must rewrite the homepage link's text to a self-describing label "
        "so the LLM has a clear textual handle"
    )
    assert "isProjectHomepage" in src and "+= 200" in src, (
        "JS must boost the homepage link's score so it lands in the top-N "
        "visible_elements"
    )


def test_safe_viewport_elements_js_downranks_github_site_logo() -> None:
    """Pin the JS code that buries GitHub's top-left site-logo link
    (aria-label='Homepage', href='https://github.com/'). Without the
    down-rank it competes with the project homepage in narration
    matching and the LLM picks the wrong one."""
    import inspect

    from showrunner import browser_scout

    src = inspect.getsource(browser_scout._safe_viewport_elements)
    assert "isSiteHomeLogo" in src, (
        "JS must detect GitHub's top-left site-logo link"
    )
    assert "score -= 300" in src, (
        "JS must heavily down-rank the site logo so it stops competing "
        "with the project homepage in visible_elements"
    )


def test_repo_map_js_resolves_heading_id_from_sibling_anchor() -> None:
    """README heading anchors: current GitHub renders <h2> with NO id; the
    stable id lives on a sibling <a.anchor id="user-content-…">. Verified
    across 6 live repos (0/81 headings had an own id). Without the fallback,
    scroll_to_anchor cues get a weak first-match text= selector. Pin the JS."""
    import inspect

    from showrunner import browser_scout

    src = inspect.getsource(browser_scout._safe_repo_map)
    assert "a.anchor[id]" in src, (
        "repo_map JS must fall back to the sibling anchor's id for headings"
    )
    assert "h.parentElement" in src


def test_repo_map_js_svg_aria_is_null_safe() -> None:
    """A file-tree row with no svg[aria-label] makes `svg` null. The `|| ''`
    MUST be OUTSIDE the `&&` — `(svg && X).toLowerCase()` throws on null and
    aborted the ENTIRE repo_map (→ is_repo=False) on real repos. Verified live
    on astral-sh/uv. Pin the null-safe form."""
    import inspect

    from showrunner import browser_scout

    src = inspect.getsource(browser_scout._safe_repo_map)
    assert "((svg && svg.getAttribute('aria-label')) || '').toLowerCase()" in src, (
        "svgAria must be null-safe: `((svg && svg.getAttribute('aria-label')) || '')`"
    )
