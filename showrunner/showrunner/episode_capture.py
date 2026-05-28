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
from .cues import BrowserCue

logger = logging.getLogger(__name__)


# Episode capture reads a larger slice of the page than the reactive
# scout's per-scene defaults — the author needs the whole README, not a
# 4k-char fold. (Landmine #4: these must be PASSED to snapshot_page;
# defining them is not enough.)
# Bumped 12_000 → 24_000 (operator feedback 2026-05-28): the previous
# cap let the LLM see only ~50% of a real README (e.g., ruff is 25k
# chars). With selective-stops behavior, the LLM needs to see the
# WHOLE README to choose which 3-5 sections are roast-worthy.
EPISODE_CAPTURE_MAX_TEXT_CHARS = 24_000
EPISODE_CAPTURE_MAX_REPO_HEADINGS = 24
# Clean README extraction budget — the README article innerText, which
# excludes nav/sidebar/footer chrome that full-body text includes.
EPISODE_README_CHAR_BUDGET = 24_000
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


_OUTLINE_KINDS = frozenset({"heading", "code", "link", "paragraph"})

# Walk the rendered README block in DOCUMENT ORDER, capturing the
# structural points the author can reference. Each entry carries an
# absolute y (window.scrollY + rect.top) so the grounder can keep cues
# moving top-to-bottom, a live selector, and the nearest preceding heading
# id as section grouping. Headings resolve to css=#id via the SIBLING anchor
# GitHub renders (the <h2> itself has no id — verified live). Links use a
# stable css=a[href=...] selector, skip in-page (#…) TOC anchors, and are
# capped per section so a link-dense block can't starve later headings out
# of the budget. Block code (<pre>) gets a short text= handle.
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
  const MAX_LINKS_PER_SECTION = 6;
  let currentSection = 'readme-root';
  let headingIdx = 0;
  let linksInSection = 0;
  const walker = document.createTreeWalker(block, NodeFilter.SHOW_ELEMENT);
  let node = walker.currentNode;
  while (node && out.length < maxEntries) {
    const tag = node.tagName ? node.tagName.toLowerCase() : '';
    const rect = node.getBoundingClientRect ? node.getBoundingClientRect() : null;
    const y = rect ? Math.round(window.scrollY + rect.top) : 0;
    if (/^h[1-3]$/.test(tag)) {
      headingIdx += 1;
      linksInSection = 0;  // reset the per-section link budget
      // GitHub renders <div.markdown-heading><h2>…</h2><a.anchor id=…></a></div>
      // — the stable id lives on the SIBLING anchor, NOT the <h2> (verified
      // against the live DOM). Read the heading's own id first, then fall back
      // to the sibling/child anchor's id so headings get a robust css=#id.
      let id = (node.getAttribute('id') || '').trim();
      if (!id && node.parentElement) {
        const a = node.parentElement.querySelector('a.anchor[id], a[id]');
        if (a) id = (a.getAttribute('id') || '').trim();
      }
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
    } else if (tag === 'pre') {
      // Block code ONLY. Inline <code> in prose is intentionally skipped:
      // matching it would flood the outline with tiny fragments AND every
      // <pre><code>…</code></pre> block would be captured twice (pre + code).
      const codeText = clean(node.innerText || node.textContent);
      if (codeText && codeText.length >= 3) {
        const firstLine = codeText.split(' ').slice(0, 12).join(' ').slice(0, 80);
        out.push({ kind: 'code', text: firstLine, selector: 'text=' + firstLine, section_id: currentSection, y: y });
      }
    } else if (tag === 'a') {
      const href = node.getAttribute('href') || '';
      const label = clean(node.innerText || node.textContent).slice(0, 80);
      // Skip in-page TOC/section anchors (#…) — navigation, not receipts — and
      // cap links per section so a link-dense block (e.g. a feature list) can't
      // exhaust the budget before the deeper headings (install/examples) are
      // captured. Verified against the live DOM.
      if (href && !href.startsWith('#') && label && linksInSection < MAX_LINKS_PER_SECTION) {
        out.push({ kind: 'link', text: label, selector: 'css=a[href=' + JSON.stringify(href) + ']', section_id: currentSection, y: y });
        linksInSection += 1;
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
    seen_selectors: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        text = str(item.get("text") or "").strip()
        selector = str(item.get("selector") or "").strip()
        if kind not in _OUTLINE_KINDS or not text or not selector:
            continue
        # Drop duplicate targets: a selector that already appeared is a
        # redundant cue, and a non-unique target is useless to the grounder
        # anyway. Also defends against any double-counting from the DOM walk.
        if selector in seen_selectors:
            continue
        seen_selectors.add(selector)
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
