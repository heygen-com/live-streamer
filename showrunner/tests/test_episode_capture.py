import pytest

from showrunner.browser_director import PageSnapshot, RepoActivity, RepoAnchor, RepoMap
from showrunner.episode_capture import EvidenceBundle, OutlineEntry


def _snapshot_with_repo_map() -> PageSnapshot:
    return PageSnapshot(
        url="https://github.com/foo/bar",
        title="foo/bar",
        visible_text="full body text here",
        viewport_elements=(
            {"index": 1, "role": "link", "text": "Docs", "selector": "css=a[href='/foo/bar/tree/main/docs']",
             "href": "https://github.com/foo/bar/tree/main/docs", "affordances": ["click", "navigate"]},
        ),
        repo_map=RepoMap(
            owner="foo",
            name="bar",
            about="A thing that does the thing.",
            homepage_url="https://bar.example",
            anchors=(
                RepoAnchor(id="readme-root", kind="readme_root", label="README", selector="#readme"),
                RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),
            ),
            file_tree=(),
            package_files=("pyproject.toml",),
            activity=RepoActivity(last_commit_text="3 days ago", open_issues_text="47"),
        ),
    )


def test_evidence_bundle_exposes_author_inputs() -> None:
    snap = _snapshot_with_repo_map()
    outline = (
        OutlineEntry(order=0, kind="heading", text="bar", selector="css=#readme", section_id="readme-root", y_offset=100),
        OutlineEntry(order=1, kind="heading", text="Installation", selector="css=#installation", section_id="readme-heading-01", y_offset=2400),
        OutlineEntry(order=2, kind="code", text="pip install bar", selector="text=pip install bar", section_id="readme-heading-01", y_offset=2500),
    )
    bundle = EvidenceBundle(
        repo_url="https://github.com/foo/bar",
        snapshot=snap,
        readme_text="bar\n\nA thing.\n\nInstallation\n\npip install bar",
        outline=outline,
    )
    assert bundle.repo_url == "https://github.com/foo/bar"
    assert bundle.readme_text.startswith("bar")
    assert bundle.anchors == snap.repo_map.anchors
    assert bundle.about == "A thing that does the thing."
    assert bundle.homepage_url == "https://bar.example"
    assert bundle.package_files == ("pyproject.toml",)
    assert bundle.activity is not None and bundle.activity.open_issues_text == "47"
    # outline is exposed in document order (ascending order index, non-decreasing y).
    assert [e.order for e in bundle.outline] == [0, 1, 2]
    assert all(b.y_offset >= a.y_offset for a, b in zip(bundle.outline, bundle.outline[1:]))


def test_evidence_bundle_handles_non_repo_page() -> None:
    snap = PageSnapshot(url="https://github.com/trending", title="Trending", repo_map=None)
    bundle = EvidenceBundle(repo_url="https://github.com/trending", snapshot=snap, readme_text="", outline=())
    assert bundle.anchors == ()
    assert bundle.about is None
    assert bundle.homepage_url is None
    assert bundle.package_files == ()
    assert bundle.activity is None
    assert bundle.is_repo is False


def test_evidence_bundle_is_repo_true_when_repo_map_present() -> None:
    bundle = EvidenceBundle(repo_url="https://github.com/foo/bar", snapshot=_snapshot_with_repo_map(), readme_text="x", outline=())
    assert bundle.is_repo is True


# ─── Task 3: clean README extraction ────────────────────────────────────────

from showrunner.episode_capture import _extract_readme_text, _truncate_readme


class FakeReadmePage:
    """Routes `evaluate` by unique substring (mirrors test_browser_scout)."""

    def __init__(self, *, readme: str | None) -> None:
        self.url = "https://github.com/foo/bar"
        self._readme = readme

    async def evaluate(self, script: str, *args):
        if "markdown-body" in script:
            return self._readme
        return None


@pytest.mark.asyncio
async def test_extract_readme_text_returns_clean_article_text() -> None:
    page = FakeReadmePage(readme="bar\n\nInstall: pip install bar\n\nUsage ...")
    text = await _extract_readme_text(page)
    assert "pip install bar" in text


@pytest.mark.asyncio
async def test_extract_readme_text_empty_when_no_readme_block() -> None:
    page = FakeReadmePage(readme=None)
    text = await _extract_readme_text(page)
    assert text == ""


@pytest.mark.asyncio
async def test_extract_readme_text_tolerates_evaluate_failure() -> None:
    class Boom:
        url = "https://github.com/foo/bar"

        async def evaluate(self, script, *args):
            raise RuntimeError("page detached")

    assert await _extract_readme_text(Boom()) == ""


def test_truncate_readme_caps_and_marks() -> None:
    assert _truncate_readme("x" * 100, budget=10).endswith("…")
    assert _truncate_readme("short", budget=100) == "short"


# ─── Task 4: document-ordered full-page outline ─────────────────────────────

import inspect  # noqa: E402

from showrunner import episode_capture  # noqa: E402
from showrunner.episode_capture import _extract_page_outline, _outline_from_raw  # noqa: E402


def test_outline_from_raw_orders_and_groups() -> None:
    raw = [
        {"kind": "heading", "text": "bar", "selector": "css=#readme", "section_id": "readme-root", "y": 100},
        {"kind": "heading", "text": "Installation", "selector": "css=#installation", "section_id": "readme-heading-01", "y": 2400},
        {"kind": "code", "text": "pip install bar", "selector": "text=pip install bar", "section_id": "readme-heading-01", "y": 2500},
        {"kind": "link", "text": "Live demo", "selector": "css=a[href='https://bar.example']", "section_id": "readme-heading-01", "y": 2600},
    ]
    outline = _outline_from_raw(raw, max_entries=60)
    assert [e.order for e in outline] == [0, 1, 2, 3]
    assert [e.kind for e in outline] == ["heading", "heading", "code", "link"]
    assert outline[2].section_id == "readme-heading-01"
    assert outline[1].y_offset == 2400.0
    # non-decreasing y (document order)
    assert all(b.y_offset >= a.y_offset for a, b in zip(outline, outline[1:]))


def test_outline_from_raw_drops_malformed_and_caps() -> None:
    raw = [
        {"kind": "heading", "text": "", "selector": "css=#x", "y": 1},        # empty text → dropped
        {"kind": "heading", "text": "ok", "selector": "", "y": 2},            # empty selector → dropped
        {"kind": "weird", "text": "ok", "selector": "css=#y", "y": 3},        # unknown kind → dropped
        {"kind": "heading", "text": "kept", "selector": "css=#z", "y": 4},    # kept
    ]
    outline = _outline_from_raw(raw, max_entries=60)
    assert [e.text for e in outline] == ["kept"]
    # cap respected
    big = [{"kind": "heading", "text": f"h{i}", "selector": f"css=#h{i}", "y": i} for i in range(100)]
    assert len(_outline_from_raw(big, max_entries=10)) == 10


@pytest.mark.asyncio
async def test_extract_page_outline_tolerates_failure() -> None:
    class Boom:
        url = "https://github.com/foo/bar"

        async def evaluate(self, script, *args):
            raise RuntimeError("detached")

    assert await _extract_page_outline(Boom()) == ()


def test_outline_js_walks_markdown_body_in_document_order() -> None:
    """Pin the JS so it walks the README block and records y + section."""
    src = episode_capture._PAGE_OUTLINE_JS
    assert "markdown-body" in src
    assert "getBoundingClientRect" in src
    assert "scrollY" in src  # absolute y_offset, not viewport-relative
    assert "h1, h2, h3" in src or "H1" in src or "h[1-3]" in src


def test_outline_js_captures_block_code_not_inline_code() -> None:
    """Pin: the outline JS captures BLOCK code (<pre>) but NOT bare inline
    <code>. Matching inline <code> would flood the outline with tiny prose
    fragments, and <pre><code>…</code></pre> would be double-counted."""
    src = episode_capture._PAGE_OUTLINE_JS
    assert "=== 'pre'" in src
    assert "=== 'code'" not in src


def test_outline_js_captures_images_and_video() -> None:
    """2026-06-03: README screenshots/diagrams/GIFs (<img>) and demo videos
    (<video>) are captured so the host can SHOW and react to them instead of
    skipping them. Images key off ALT text (GitHub camo rewrites src), badges
    are skipped, and there's a per-section image cap. 'image'/'video' must be
    valid outline kinds or _outline_from_raw drops them."""
    src = episode_capture._PAGE_OUTLINE_JS
    assert "=== 'img'" in src
    assert "=== 'video'" in src
    assert "img[alt=" in src               # alt-based selector (camo-safe)
    assert "MAX_IMAGES_PER_SECTION" in src
    assert "shields.io" in src             # badge skip (src host)
    assert "trendshift" in src             # Trendshift badges skipped too (2026-06-03)
    assert "image" in episode_capture._OUTLINE_KINDS
    assert "video" in episode_capture._OUTLINE_KINDS
    # an image outline row survives _outline_from_raw and keeps its selector
    rows = _outline_from_raw([
        {"kind": "image", "text": "GIF: a live demo", "selector": "css=img[alt=\"a live demo\"]",
         "section_id": "css=#demo", "y": 800},
    ], max_entries=60)
    assert len(rows) == 1 and rows[0].kind == "image" and rows[0].selector.startswith("css=img[alt=")


def test_outline_js_resolves_heading_id_from_sibling_anchor() -> None:
    """Verified against live GitHub: the <h2> has no id; the stable id lives on
    a sibling <a.anchor id=...>. The JS must fall back to the sibling/child
    anchor's id so headings get a robust css=#id selector (not a weak text=)."""
    src = episode_capture._PAGE_OUTLINE_JS
    assert "a.anchor[id]" in src
    assert "parentElement.querySelector" in src


def test_outline_js_skips_toc_links_and_caps_per_section() -> None:
    """Verified live: in-page (#…) TOC anchors are navigation noise, and a
    link-dense section can exhaust the budget before deeper headings. The JS
    must skip href^='#' links and cap links per section."""
    src = episode_capture._PAGE_OUTLINE_JS
    assert "startsWith('#')" in src
    assert "MAX_LINKS_PER_SECTION" in src
    assert "linksInSection = 0" in src  # reset on each heading


def test_outline_from_raw_dedupes_repeated_selector() -> None:
    """A selector that already appeared is a redundant target — dropped.
    Defends against any double-counting and against non-unique targets; the
    surviving entries keep a contiguous `order`."""
    raw = [
        {"kind": "code", "text": "pip install bar", "selector": "text=pip install bar", "y": 100},
        {"kind": "code", "text": "pip install bar", "selector": "text=pip install bar", "y": 101},  # dup selector
        {"kind": "heading", "text": "Install", "selector": "css=#install", "y": 90},
    ]
    outline = _outline_from_raw(raw, max_entries=60)
    assert [e.selector for e in outline] == ["text=pip install bar", "css=#install"]
    assert [e.order for e in outline] == [0, 1]  # order stays contiguous after dedup


# ─── Task 5: capture_repo orchestration ─────────────────────────────────────

from showrunner.browser_scout import ScoutLimits  # noqa: E402
from showrunner.cues import BrowserCue  # noqa: E402
from showrunner.episode_capture import capture_repo  # noqa: E402


class FakeExecutor:
    """Captures the navigate cue + serves a snapshot/readme/outline."""

    def __init__(self, *, snapshot: PageSnapshot, readme: str, outline_raw: list) -> None:
        self._snapshot = snapshot
        self._readme = readme
        self._outline_raw = outline_raw
        self.executed: list[BrowserCue] = []
        self.snapshot_limits = None

    async def execute(self, cue: BrowserCue):
        self.executed.append(cue)

        class _R:
            ok = True
            detail = ""
        return _R()

    async def snapshot(self, *, limits: ScoutLimits | None = None):
        self.snapshot_limits = limits
        return self._snapshot

    # capture_repo reaches the live page only through these two extractors,
    # which it calls with executor.page; expose a fake page.
    @property
    def page(self):
        readme, outline_raw = self._readme, self._outline_raw

        class _Page:
            url = "https://github.com/foo/bar"

            async def evaluate(self, script, *args):
                if "markdown-body" in script and "getBoundingClientRect" not in script:
                    return readme
                if "getBoundingClientRect" in script:
                    return outline_raw
                return None

        return _Page()


@pytest.mark.asyncio
async def test_capture_repo_navigates_once_and_builds_bundle() -> None:
    snap = _snapshot_with_repo_map()
    outline_raw = [
        {"kind": "heading", "text": "Installation", "selector": "css=#installation", "section_id": "css=#installation", "y": 2400},
        {"kind": "code", "text": "pip install bar", "selector": "text=pip install bar", "section_id": "css=#installation", "y": 2500},
    ]
    ex = FakeExecutor(snapshot=snap, readme="bar\n\nInstallation\n\npip install bar", outline_raw=outline_raw)

    bundle = await capture_repo(ex, "https://github.com/foo/bar")

    # navigated exactly once, to the repo url
    assert [(c.op, c.target) for c in ex.executed] == [("navigate", "https://github.com/foo/bar")]
    # raised limits were passed (Landmine #4); bumped to 60k 2026-06-03 so even
    # a long README reaches the LLM whole (cost is not the constraint).
    assert ex.snapshot_limits == ScoutLimits(
        max_text_chars=60_000, max_repo_headings=24,
    )
    assert bundle.is_repo is True
    assert "pip install bar" in bundle.readme_text
    assert [e.kind for e in bundle.outline] == ["heading", "code"]
    assert bundle.anchors == snap.repo_map.anchors


@pytest.mark.asyncio
async def test_capture_repo_logs_capture_event(caplog) -> None:
    import logging
    snap = _snapshot_with_repo_map()
    ex = FakeExecutor(snapshot=snap, readme="x" * 5000, outline_raw=[])
    with caplog.at_level(logging.INFO):
        await capture_repo(ex, "https://github.com/foo/bar")
    assert any("episode.capture" in r.message or "episode.capture" in str(r.args) for r in caplog.records)


# ── Blocked-page sentinel (2026-06-04) ──────────────────────────────────────
from showrunner.browser_director import PageSnapshot  # noqa: E402
from showrunner.episode_capture import blocked_page_reason  # noqa: E402


def test_blocked_page_reason_flags_cloudflare_challenge() -> None:
    snap = PageSnapshot(url="https://github.com/foo/bar", title="Just a moment...",
                        visible_text="Checking your browser before accessing github.com")
    assert blocked_page_reason(snap) == "cloudflare_challenge"


def test_blocked_page_reason_flags_github_rate_limit_in_text() -> None:
    snap = PageSnapshot(url="https://github.com/foo/bar", title="GitHub",
                        visible_text="Whoa there! You have exceeded a secondary rate limit.")
    assert blocked_page_reason(snap) is not None


def test_blocked_page_reason_flags_github_404() -> None:
    snap = PageSnapshot(url="https://github.com/foo/gone", title="Page not found",
                        visible_text="This is not the web page you are looking for.")
    assert blocked_page_reason(snap) == "github_404"


def test_blocked_page_reason_does_not_flag_a_real_rate_limiter_repo() -> None:
    # The critical false-positive guard: a repo that is ABOUT rate limiting must
    # NOT be flagged. Its title is "owner/repo: ..." and the README mentions
    # rate limits, but none of the block-page signatures appear.
    snap = PageSnapshot(
        url="https://github.com/express-rate-limit/express-rate-limit",
        title="express-rate-limit/express-rate-limit: Basic rate-limiting middleware · GitHub",
        visible_text="A basic rate-limiting middleware for Express. Limit repeated requests "
                     "to public APIs. Returns 429 Too Many Requests when the rate limit is exceeded.",
    )
    assert blocked_page_reason(snap) is None


def test_blocked_page_reason_none_on_empty_and_normal_repo() -> None:
    assert blocked_page_reason(PageSnapshot(url="https://github.com/a/b")) is None
    assert blocked_page_reason(PageSnapshot(
        url="https://github.com/astral-sh/ruff",
        title="astral-sh/ruff: An extremely fast Python linter · GitHub",
        visible_text="An extremely fast Python linter and code formatter, written in Rust.",
    )) is None
