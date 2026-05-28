# Episode v2 — Plan 1: Rich Capture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty. Do not amend/rebase/push.

**Goal:** Build the single-snapshot **EvidenceBundle** for a GitHub repo — clean full README text + a document-ordered full-page outline (headings, code blocks, links with positions) + heading anchors with live selectors + file tree + activity — from ONE hidden-browser navigation, with raised capture limits actually applied.

**Architecture:** Add an optional `limits=` to `BrowserExecutor.snapshot` (backward-compatible), then create a new `episode_capture` module that navigates the hidden/preflight executor once, takes the rich snapshot, and runs two extra `page.evaluate` passes (clean README text + ordered page outline) to assemble an `EvidenceBundle`. The reactive path and `PageSnapshot`/`snapshot_page` output shape are untouched — all new extraction lives in `episode_capture`.

**Tech Stack:** Python 3.12, Playwright (async), `pytest` + `pytest-asyncio`. Tests run from `showrunner/` with `uv run pytest -q`.

**Why this plan first:** Capture is the dependency root — the episode author (Plan 2) and grounder (Plan 3) both consume the `EvidenceBundle`. It is fully unit-testable against fake pages (the established `test_browser_scout.py` pattern), so it ships and proves out before any LLM or runtime wiring. Episode mode stays OFF; nothing in the live loop calls this yet.

**Baseline note:** the working tree currently has 3 failing tests from an uncommitted `browser_director.py` edit (the `text=`-click rejection) that the operator chose to keep. Those are unrelated to this plan; fix them in Plan 3 (grounder) where the click-selector rule applies. Plan 1 must not increase the failure count.

> **✅ EXECUTED + audited (2026-05-27).** Live code in `episode_capture.py` is ahead of the Task 4 snippet below in two ways the audit fixed: the outline JS matches **`<pre>` block code only** (not `|| tag === 'code'` — that double-counted `<pre><code>` and captured inline code), and `_outline_from_raw` **dedupes repeated selectors**. Trust the code over the Task 4 snippet here. (Carry-forward: the `is_repo` non-repo guard, Landmine #5, was folded into Plan 4's `produce_episode`.)

---

## File Structure

- **Modify** `showrunner/showrunner/browser_executor.py` — import `ScoutLimits`; change `snapshot()` → `snapshot(*, limits: ScoutLimits | None = None)`, forwarding to `snapshot_page`. One responsibility: expose capture limits on the public snapshot API. Backward-compatible (existing no-arg callers, e.g. `browser_pipeline._guard_after_navigation`, keep default behavior).
- **Create** `showrunner/showrunner/episode_capture.py` — the EvidenceBundle + the capture orchestration + the two new `page.evaluate` extractors. One responsibility: turn one navigation into a complete evidence bundle for the episode author. Imports `ScoutLimits`/`snapshot_page` from `browser_scout` and `PageSnapshot`/`RepoMap` types from `browser_director`.
- **Create** `showrunner/tests/test_episode_capture.py` — unit tests against fake pages (mirrors `test_browser_scout.py`), plus `inspect.getsource` pins for the JS extractors (mirrors the existing JS-pinning tests).
- **Modify** `showrunner/tests/test_browser_executor.py` — add one test that `snapshot(limits=...)` forwards the limits (monkeypatched `snapshot_page`).

---

## Task 1: `BrowserExecutor.snapshot(*, limits=None)`

**Files:**
- Modify: `showrunner/showrunner/browser_executor.py:16` (import) and `:265-267` (method)
- Test: `showrunner/tests/test_browser_executor.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_browser_executor.py` (top-level, alongside existing tests):

```python
import pytest

from showrunner import browser_executor
from showrunner.browser_director import PageSnapshot
from showrunner.browser_scout import ScoutLimits


@pytest.mark.asyncio
async def test_snapshot_forwards_limits(monkeypatch):
    captured = {}

    async def fake_snapshot_page(page, limits=ScoutLimits()):
        captured["limits"] = limits
        captured["page"] = page
        return PageSnapshot(url="https://github.com/foo/bar")

    monkeypatch.setattr(browser_executor, "snapshot_page", fake_snapshot_page)

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)

    async def _noop_start():
        return None

    sentinel_page = object()
    monkeypatch.setattr(ex, "start", _noop_start, raising=False)
    object.__setattr__(ex, "_page", sentinel_page) if False else setattr(ex, "_page_for_test", sentinel_page)
    # `page` is a property on the real class; bypass it for the unit test.
    monkeypatch.setattr(type(ex), "page", property(lambda self: sentinel_page), raising=False)

    limits = ScoutLimits(max_text_chars=12_000, max_repo_headings=24)
    snap = await ex.snapshot(limits=limits)

    assert snap.url == "https://github.com/foo/bar"
    assert captured["limits"] == limits
    assert captured["page"] is sentinel_page


@pytest.mark.asyncio
async def test_snapshot_defaults_to_standard_limits(monkeypatch):
    captured = {}

    async def fake_snapshot_page(page, limits=ScoutLimits()):
        captured["limits"] = limits
        return PageSnapshot(url="https://github.com/foo/bar")

    monkeypatch.setattr(browser_executor, "snapshot_page", fake_snapshot_page)
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)

    async def _noop_start():
        return None

    monkeypatch.setattr(ex, "start", _noop_start, raising=False)
    monkeypatch.setattr(type(ex), "page", property(lambda self: object()), raising=False)

    await ex.snapshot()
    assert captured["limits"] == ScoutLimits()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_browser_executor.py::test_snapshot_forwards_limits -q`
Expected: FAIL — `snapshot()` takes no `limits` keyword (TypeError) or `ScoutLimits` import missing.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/browser_executor.py`, change the import at line 16:

```python
from .browser_scout import ScoutLimits, snapshot_page
```

Change the `snapshot` method (currently around line 265):

```python
    async def snapshot(self, *, limits: ScoutLimits | None = None):
        await self.start()
        return await snapshot_page(self.page, limits or ScoutLimits())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_browser_executor.py -q`
Expected: PASS (including the two new tests). Then `cd showrunner && uv run pytest -q` — failure count must stay at the pre-plan baseline (the 3 known director failures), not increase.

- [ ] **Step 5: Report**

Report: files changed, full `uv run pytest -q` summary line, and confirm the 3 known-failing director tests are the ONLY failures.

---

## Task 2: `EvidenceBundle` + `OutlineEntry` dataclasses

**Files:**
- Create: `showrunner/showrunner/episode_capture.py`
- Test: `showrunner/tests/test_episode_capture.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_episode_capture.py`:

```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'showrunner.episode_capture'`.

- [ ] **Step 3: Implement the dataclasses**

Create `showrunner/showrunner/episode_capture.py`:

```python
"""Single-snapshot evidence capture for the Episode v2 author.

One navigation of the hidden browser yields everything the episode
author needs: the full clean README, a document-ordered outline of the
whole page (headings, code blocks, links — each with a live selector,
section grouping, and vertical position), plus the structured repo_map
(anchors, file tree, activity) the reactive scout already extracts.

The reactive `PageSnapshot` / `snapshot_page` shape is untouched — all
new extraction lives here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .browser_director import PageSnapshot, RepoActivity, RepoAnchor
from .browser_scout import ScoutLimits, snapshot_page

logger = logging.getLogger(__name__)


# Episode capture reads a larger slice of the page than the reactive
# scout's per-scene defaults — the author needs the whole README, not a
# 4k-char fold. (Landmine #4: these must be PASSED to snapshot_page;
# defining them is not enough.)
EPISODE_CAPTURE_MAX_TEXT_CHARS = 12_000
EPISODE_CAPTURE_MAX_REPO_HEADINGS = 24
# Clean README extraction budget — the README article innerText, which
# excludes nav/sidebar/footer chrome that full-body text includes.
EPISODE_README_CHAR_BUDGET = 12_000
# Document-ordered outline cap. Enough to cover a long README's
# structure without flooding the author prompt.
EPISODE_OUTLINE_MAX_ENTRIES = 60


@dataclass(frozen=True)
class OutlineEntry:
    """One ordered point on the page the author can reference.

    `order` is the document-order index (0 = first). `y_offset` is the
    element's absolute top in CSS px at capture time — used by the
    grounder to keep cues moving top-to-bottom. `selector` is a LIVE
    selector (`css=#id` / `css=a[href=...]` / `text=<short>`) the
    executor re-resolves at fire time. `section_id` groups the entry
    under the nearest preceding heading anchor id.
    """

    order: int
    kind: str  # "heading" | "code" | "link" | "paragraph"
    text: str
    selector: str
    section_id: str | None = None
    y_offset: float = 0.0


@dataclass(frozen=True)
class EvidenceBundle:
    """Everything the episode author plans from — one navigation's worth."""

    repo_url: str
    snapshot: PageSnapshot
    readme_text: str
    outline: tuple[OutlineEntry, ...]

    @property
    def is_repo(self) -> bool:
        return self.snapshot.repo_map is not None

    @property
    def anchors(self) -> tuple[RepoAnchor, ...]:
        rm = self.snapshot.repo_map
        return rm.anchors if rm is not None else ()

    @property
    def about(self) -> str | None:
        rm = self.snapshot.repo_map
        return rm.about if rm is not None else None

    @property
    def homepage_url(self) -> str | None:
        rm = self.snapshot.repo_map
        return rm.homepage_url if rm is not None else None

    @property
    def package_files(self) -> tuple[str, ...]:
        rm = self.snapshot.repo_map
        return rm.package_files if rm is not None else ()

    @property
    def file_tree(self):
        rm = self.snapshot.repo_map
        return rm.file_tree if rm is not None else ()

    @property
    def activity(self) -> RepoActivity | None:
        rm = self.snapshot.repo_map
        return rm.activity if rm is not None else None

    @property
    def viewport_elements(self) -> tuple[dict, ...]:
        return self.snapshot.viewport_elements
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: PASS (3 tests).

- [ ] **Step 5: Report**

Report: new file, test results.

---

## Task 3: Clean README extraction (`_extract_readme_text`)

**Files:**
- Modify: `showrunner/showrunner/episode_capture.py`
- Test: `showrunner/tests/test_episode_capture.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_capture.py`:

```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: FAIL — `_extract_readme_text` / `_truncate_readme` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_capture.py`:

```python
_README_TEXT_JS = r"""
() => {
  const block =
    document.querySelector('article.markdown-body') ||
    document.querySelector('.markdown-body') ||
    document.querySelector('#readme article') ||
    document.querySelector('#readme');
  if (!block) return null;
  const text = block.innerText || block.textContent || '';
  return text;
}
"""


def _truncate_readme(text: str, *, budget: int = EPISODE_README_CHAR_BUDGET) -> str:
    text = (text or "").strip()
    if len(text) <= budget:
        return text
    return text[: max(0, budget - 1)].rstrip() + "…"


async def _extract_readme_text(page, *, budget: int = EPISODE_README_CHAR_BUDGET) -> str:
    """Clean README text from the rendered markdown article block.

    Unlike `PageSnapshot.visible_text` (full-body innerText, includes
    nav/sidebar/footer), this is the README prose only. Returns "" when
    there is no README block or extraction fails — never raises.
    """
    try:
        raw = await page.evaluate(_README_TEXT_JS)
    except Exception:  # noqa: BLE001 - capture must not crash the show
        return ""
    if not isinstance(raw, str):
        return ""
    return _truncate_readme(raw, budget=budget)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 4: Document-ordered full-page outline (`_extract_page_outline`)

**Files:**
- Modify: `showrunner/showrunner/episode_capture.py`
- Test: `showrunner/tests/test_episode_capture.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_capture.py`:

```python
import inspect

from showrunner import episode_capture
from showrunner.episode_capture import _extract_page_outline, _outline_from_raw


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
    src = inspect.getsource(episode_capture._PAGE_OUTLINE_JS) if False else episode_capture._PAGE_OUTLINE_JS
    assert "markdown-body" in src
    assert "getBoundingClientRect" in src
    assert "scrollY" in src  # absolute y_offset, not viewport-relative
    assert "h1, h2, h3" in src or "H1" in src
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: FAIL — `_extract_page_outline` / `_outline_from_raw` / `_PAGE_OUTLINE_JS` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_capture.py`:

```python
_OUTLINE_KINDS = frozenset({"heading", "code", "link", "paragraph"})

# Walk the rendered README block in DOCUMENT ORDER, capturing the
# structural points the author can reference. Each entry carries an
# absolute y (window.scrollY + rect.top) so the grounder can keep cues
# moving top-to-bottom, a live selector, and the nearest preceding
# heading id as section grouping. Links use a stable css=a[href=...]
# selector; headings prefer css=#id; code/paragraph fall back to a short
# text= handle.
_PAGE_OUTLINE_JS = r"""
(maxEntries) => {
  const block =
    document.querySelector('article.markdown-body') ||
    document.querySelector('.markdown-body') ||
    document.querySelector('#readme article') ||
    document.querySelector('#readme');
  if (!block) return [];
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  let currentSection = 'readme-root';
  let headingIdx = 0;
  const walker = document.createTreeWalker(block, NodeFilter.SHOW_ELEMENT);
  let node = walker.currentNode;
  while (node && out.length < maxEntries) {
    const tag = node.tagName ? node.tagName.toLowerCase() : '';
    const rect = node.getBoundingClientRect ? node.getBoundingClientRect() : null;
    const y = rect ? Math.round(window.scrollY + rect.top) : 0;
    if (/^h[1-3]$/.test(tag)) {
      headingIdx += 1;
      const id = (node.getAttribute('id') || '').trim();
      currentSection = id ? ('css=#' + id) : ('readme-heading-' + String(headingIdx).padStart(2, '0'));
      const label = clean(node.innerText || node.textContent).slice(0, 80);
      if (label) {
        out.push({
          kind: 'heading', text: label,
          selector: id ? ('css=#' + id) : ('text=' + label),
          section_id: id ? ('css=#' + id) : null,
          y: y,
        });
      }
    } else if (tag === 'pre' || tag === 'code') {
      const codeText = clean(node.innerText || node.textContent);
      if (codeText && codeText.length >= 3) {
        const firstLine = codeText.split(' ').slice(0, 12).join(' ').slice(0, 80);
        out.push({ kind: 'code', text: firstLine, selector: 'text=' + firstLine, section_id: currentSection, y: y });
      }
    } else if (tag === 'a') {
      const href = node.getAttribute('href') || '';
      const label = clean(node.innerText || node.textContent).slice(0, 80);
      if (href && label) {
        out.push({ kind: 'link', text: label, selector: 'css=a[href=' + JSON.stringify(href) + ']', section_id: currentSection, y: y });
      }
    }
    node = walker.nextNode();
  }
  return out;
}
"""


def _outline_from_raw(raw, *, max_entries: int = EPISODE_OUTLINE_MAX_ENTRIES) -> tuple[OutlineEntry, ...]:
    if not isinstance(raw, list):
        return ()
    entries: list[OutlineEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        text = str(item.get("text") or "").strip()
        selector = str(item.get("selector") or "").strip()
        if kind not in _OUTLINE_KINDS or not text or not selector:
            continue
        section = item.get("section_id")
        section_id = str(section).strip() if isinstance(section, str) and section.strip() else None
        try:
            y_offset = float(item.get("y") or 0.0)
        except (TypeError, ValueError):
            y_offset = 0.0
        entries.append(
            OutlineEntry(
                order=len(entries),
                kind=kind,
                text=text,
                selector=selector,
                section_id=section_id,
                y_offset=y_offset,
            )
        )
        if len(entries) >= max_entries:
            break
    return tuple(entries)


async def _extract_page_outline(page, *, max_entries: int = EPISODE_OUTLINE_MAX_ENTRIES) -> tuple[OutlineEntry, ...]:
    """Document-ordered outline of the README block. Never raises."""
    try:
        raw = await page.evaluate(_PAGE_OUTLINE_JS, max_entries)
    except Exception:  # noqa: BLE001 - capture must not crash the show
        return ()
    return _outline_from_raw(raw, max_entries=max_entries)
```

Note: the `test_outline_js_walks_markdown_body_in_document_order` test references `episode_capture._PAGE_OUTLINE_JS` directly (a module string), so the `inspect.getsource` line in the test draft collapses to reading the string — keep the test's final assertions against the `_PAGE_OUTLINE_JS` string value.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 5: `capture_repo` orchestration + structured log

**Files:**
- Modify: `showrunner/showrunner/episode_capture.py`
- Test: `showrunner/tests/test_episode_capture.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_capture.py`:

```python
from showrunner.browser_scout import ScoutLimits
from showrunner.cues import BrowserCue
from showrunner.episode_capture import capture_repo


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
    # raised limits were passed (Landmine #4)
    assert ex.snapshot_limits == ScoutLimits(
        max_text_chars=12_000, max_repo_headings=24,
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: FAIL — `capture_repo` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_capture.py`:

```python
from .cues import BrowserCue


async def capture_repo(
    executor,
    url: str,
    *,
    limits: ScoutLimits | None = None,
) -> EvidenceBundle:
    """Navigate the (hidden) executor to `url` ONCE and assemble the bundle.

    `executor` is a BrowserExecutor (the preflight/hidden one in
    production). Requires `scout_navigation_mode=shadow_preflight` so a
    hidden executor exists (Landmine #7) — the caller owns that wiring.
    """
    if limits is None:
        limits = ScoutLimits(
            max_text_chars=EPISODE_CAPTURE_MAX_TEXT_CHARS,
            max_repo_headings=EPISODE_CAPTURE_MAX_REPO_HEADINGS,
        )
    await executor.execute(BrowserCue(op="navigate", target=url))
    snapshot = await executor.snapshot(limits=limits)
    readme_text = await _extract_readme_text(executor.page)
    outline = await _extract_page_outline(executor.page)
    bundle = EvidenceBundle(
        repo_url=url,
        snapshot=snapshot,
        readme_text=readme_text,
        outline=outline,
    )
    logger.info(
        "episode.capture url=%s is_repo=%s readme_chars=%s outline_entries=%s anchors=%s elements=%s",
        url,
        bundle.is_repo,
        len(readme_text),
        len(outline),
        len(bundle.anchors),
        len(bundle.viewport_elements),
    )
    return bundle
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_capture.py -q`
Expected: PASS (all capture tests).

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report: every file changed/created, the full summary line, and confirm the ONLY failures are the 3 pre-existing director tests (this plan must not add failures). Note any uncertainty about the JS extractors (they are unit-tested only at the Python-assembly layer + source-pin layer; they need a live-browser smoke in a later phase).

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements decision #4 (full-page document-ordered capture + clean README) and Landmine #4 (raised limits actually passed) from the spec's "Post-audit verification & locked decisions" section. Does not touch the reactive path (`snapshot()` change is backward-compatible; `snapshot_page`/`PageSnapshot` unchanged). Episode mode stays OFF (nothing calls `capture_repo` in the live loop yet — that's Plan 4).
- **Placeholder scan:** none — every code step has complete code; JS extractors are complete (modeled on the verified `browser_scout` JS).
- **Type consistency:** `OutlineEntry`/`EvidenceBundle` field names are identical across Tasks 2–5; `capture_repo` returns `EvidenceBundle`; `_outline_from_raw` returns `tuple[OutlineEntry, ...]`; `snapshot(*, limits=)` matches the Task-1 signature used by the FakeExecutor.
- **Known limitation (honest):** the two `page.evaluate` JS blocks run in a real browser and are only unit-tested at the Python-assembly + source-pin level (the established repo pattern). A live-browser smoke against 2–3 real repos belongs in the capture-validation step of a later phase before relying on outline `y_offset` ordering on stream.

---

## Roadmap — subsequent plans (write each as its own plan file before executing)

Each subsequent plan keeps episode mode OFF by default, the reactive path byte-for-byte unchanged, report-only (no commits), and the suite green. Detailed file lists + signatures + test assertions are in the spec's section F and the "locked decisions" section.

- **Plan 2 — Episode author (1 LLM call).** `episode_author.py`: `Scene`/`CueIntent` dataclasses, `parse_episode(raw)` (fence-strip + `raw_decode`, ported from `_loads_object`), `author_episode(client, *, bundle, memory) -> list[Scene]`, and the system prompt = **SHOW_VOICE slice** (NOT the whole `STABLE_SYSTEM_PROMPT`) + storyboard header + the bouncer calibration ladder + `verdict {score, line}`. Tests: fenced/prose JSON parses; ordered scenes with cue_intents; verdict parsed; garbled-field tolerance.
- **Plan 3 — Grounder.** `episode_grounder.py` (port `episode_grounding.py` from archive): cue_intent → cue, **point-first auto-scroll-to-center** model, section-scoped uniqueness + degradation ladder, `scroll_to_anchor` `value=selector`, backward-jump guard using `OutlineEntry.y_offset`, density check, `compile_segment` validation, and **route scenes through the director safety stack with viewport-scroll-last relaxed**. **Fix the 3 stale director tests here** (`text=README.md` → `element:N`/`css=a[href]`). Also: make the episode `point` path smooth-scroll (mirror `_highlight`). Tests: Landmines #2/#3 asserted, density, over-cap trim re-validates, backward-jump smoothed.
- **Plan 4 — Scene queue + push through the reactive runtime.** Thin episode scene queue feeding the existing `_planned_slot`/pusher behind an `episode_mode` flag; fallback to reactive on author/ground failure or empty queue; URL-match divergence guard; `CommitQueue.discard(segment_id)`. Wire `capture_repo` into the loop. Tests: scenes push in order through fakes; fallback paths; `compile_call_count == 1`.
- **Plan 5 — Chat queue transfer (operator priority: "from day one").** Cherry-pick from `episode-system-archive`: `queue.html`, `ticker.html`, `producer_queue.py`, the `http_server.py` overlay endpoint (`_read_chat_queue_overlay` + routes), and the `run_autonomous_loop.py` wiring that constructs `ChatRequestQueue` and passes `chat_queue=` into `AutonomousLoop` (re-applied onto current `dev`, not a raw checkout). Chat repo → full episode; submitter threaded; scout = filler. Tests: chat repo preempts scout; submitter carried; `mark_fired` on start; empty queue → scout filler; overlay endpoint fail-safe.
- **Plan 6 — Memory.** Port `show_ledger.py` (episode-summary history) + feed `RepoRoastState` coverage + recent summaries into `author_episode`. Tests: author input carries coverage + summaries; cross-episode repetition suppressed.
- **Plan 7 — Verdict persistence + leaderboard.** `verdicts.sqlite` (fail-safe) written on episode completion with submitter; fail-safe `/overlay/leaderboard` read endpoint; **spoken-on-reveal** number ties to the stored number (one judgment). Tests: verdict persisted with submitter; leaderboard reads across a simulated restart; fail-safe on missing/corrupt DB.

---

## Execution Handoff

Plan 1 complete and saved. Two execution options:

1. **Subagent-Driven (recommended)** — dispatch a fresh subagent per task, review between tasks, fast iteration. (REQUIRED SUB-SKILL: superpowers:subagent-driven-development.)
2. **Inline Execution** — execute Tasks 1–5 in this session with checkpoints. (REQUIRED SUB-SKILL: superpowers:executing-plans.)

Reminder for either path: **report-only, no commits** (operator standing rule).
