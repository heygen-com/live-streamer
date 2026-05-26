"""Compact page scouting for the browser director."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .browser_director import PageSnapshot, RepoAnchor, RepoMap


@dataclass(frozen=True)
class ScoutLimits:
    max_text_chars: int = 4_000
    max_viewport_text_chars: int = 2_000
    max_viewport_elements: int = 32
    max_buttons: int = 24
    max_repo_headings: int = 12


# GitHub repo page URL pattern. Matches `github.com/{owner}/{name}` and any
# sub-path under it (e.g. `/blob/main/README.md`). Owner+name extract.
_GITHUB_REPO_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[^/]+)/(?P<name>[^/?#]+)(/.*)?$"
)
# Don't treat these path prefixes as repos (settings/marketplace/etc.).
_GITHUB_NON_REPO_OWNERS = frozenset({
    "settings", "marketplace", "explore", "topics", "trending",
    "collections", "events", "sponsors", "features", "pricing",
    "enterprise", "team", "customer-stories", "security", "login",
    "join", "logout", "signup", "search", "notifications", "issues",
    "pulls", "codespaces", "organizations", "site", "about", "readme",
})


async def snapshot_page(page, limits: ScoutLimits = ScoutLimits()) -> PageSnapshot:
    title = await page.title()
    visible_text = await _safe_body_text(page)
    viewport_text = await _safe_viewport_text(page)
    viewport_elements = await _safe_viewport_elements(page, limits.max_viewport_elements)
    scroll_state = await _safe_scroll_state(page)
    buttons = await _safe_button_texts(page, limits.max_buttons)
    repo_map = await _safe_repo_map(page, limits)
    return PageSnapshot(
        url=str(page.url),
        title=_clean_text(title),
        visible_text=_truncate(_clean_text(visible_text), limits.max_text_chars),
        viewport_text=_truncate(_clean_text(viewport_text), limits.max_viewport_text_chars),
        viewport_elements=tuple(viewport_elements),
        scroll_state=scroll_state,
        visible_buttons=tuple(_limit_unique((_clean_text(button) for button in buttons), limits.max_buttons)),
        repo_map=repo_map,
    )


async def _safe_repo_map(page, limits: ScoutLimits) -> RepoMap | None:
    """Extract a structured map of a GitHub repo page if applicable.

    Returns None for non-GitHub URLs, non-repo GitHub paths, and on any
    extraction error. Never throws; the rest of the snapshot is still
    useful even if the repo_map can't be built.
    """
    url = str(page.url)
    match = _GITHUB_REPO_RE.match(url)
    if not match:
        return None
    owner = match.group("owner")
    name = match.group("name").rstrip("/")
    if owner.lower() in _GITHUB_NON_REPO_OWNERS:
        return None
    if not owner or not name:
        return None
    try:
        raw = await page.evaluate(
            r"""
            (maxHeadings) => {
              function cleanText(s) {
                return (s || '').replace(/\s+/g, ' ').trim();
              }
              // About description: a sidebar paragraph near the top-right of
              // the repo root. The structural anchor is the `.f4.my-3` class
              // GitHub uses; fall back to the page's `<meta name=description>`.
              let about = null;
              const aboutEl = document.querySelector('div.f4.my-3, p.f4.my-3, [class*="repository-description"]');
              if (aboutEl) {
                about = cleanText(aboutEl.innerText || aboutEl.textContent);
              }
              if (!about) {
                const meta = document.querySelector('meta[name="description"]');
                if (meta) about = cleanText(meta.getAttribute('content') || '');
              }
              // Homepage link: the explicit homepage in the About sidebar.
              let homepage = null;
              const homeLink = document.querySelector(
                'a[href][role="link"][rel*="nofollow"], div.BorderGrid-cell a[href][rel*="nofollow"]'
              );
              if (homeLink) {
                const href = homeLink.getAttribute('href') || '';
                if (href && /^https?:/.test(href)) homepage = href;
              }
              // README headings — only those rendered inside the
              // README article block, in document order.
              const readmeBlock =
                document.querySelector('article.markdown-body') ||
                document.querySelector('.markdown-body') ||
                document.querySelector('#readme article') ||
                document.querySelector('#readme');
              const headings = [];
              let readmeRootSelector = null;
              if (readmeBlock) {
                readmeRootSelector = '#readme';
                const headingEls = readmeBlock.querySelectorAll('h1, h2, h3');
                let idx = 0;
                for (const h of headingEls) {
                  idx += 1;
                  if (idx > maxHeadings) break;
                  const label = cleanText(h.innerText || h.textContent).slice(0, 80);
                  if (!label) continue;
                  const id = (h.getAttribute('id') || '').trim();
                  let selector = id ? ('css=#' + CSS.escape(id)) : ('text=' + label);
                  headings.push({
                    label: label,
                    tag: h.tagName.toLowerCase(),
                    selector: selector,
                  });
                }
              }
              return {
                about: about,
                homepage: homepage,
                readme_root_selector: readmeRootSelector,
                headings: headings,
              };
            }
            """,
            limits.max_repo_headings,
        )
    except Exception:
        return None

    anchors: list[RepoAnchor] = []
    if isinstance(raw, dict):
        about = raw.get("about")
        homepage = raw.get("homepage")
        readme_root_selector = raw.get("readme_root_selector")
        if about:
            anchors.append(
                RepoAnchor(
                    id="about-description",
                    kind="about_description",
                    label=str(about)[:80],
                    selector="css=div.f4.my-3, p.f4.my-3, [class*='repository-description']",
                )
            )
        if homepage:
            anchors.append(
                RepoAnchor(
                    id="homepage-link",
                    kind="homepage_link",
                    label=str(homepage)[:80],
                    selector="css=a[href][role='link'][rel*='nofollow'], div.BorderGrid-cell a[href][rel*='nofollow']",
                )
            )
        if readme_root_selector:
            anchors.append(
                RepoAnchor(
                    id="readme-root",
                    kind="readme_root",
                    label="README",
                    selector=str(readme_root_selector),
                )
            )
        for idx, heading in enumerate(raw.get("headings") or []):
            label = str(heading.get("label") or "").strip()
            selector = str(heading.get("selector") or "").strip()
            if not label or not selector:
                continue
            anchors.append(
                RepoAnchor(
                    id=f"readme-heading-{idx + 1:02d}",
                    kind="readme_heading",
                    label=label,
                    selector=selector,
                )
            )
        return RepoMap(
            owner=owner,
            name=name,
            about=str(about)[:200] if about else None,
            homepage_url=str(homepage) if homepage else None,
            anchors=tuple(anchors),
        )
    return None


async def _safe_body_text(page) -> str:
    try:
        return await page.locator("body").inner_text(timeout=1_500)
    except Exception:
        return ""


async def _safe_viewport_text(page) -> str:
    try:
        return await page.evaluate(
            """
            () => {
              const viewportWidth = window.innerWidth || document.documentElement.clientWidth || 0;
              const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
              const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
              const pieces = [];
              while (walker.nextNode()) {
                const el = walker.currentNode;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none') continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                if (rect.bottom < 0 || rect.right < 0 || rect.top > viewportHeight || rect.left > viewportWidth) continue;
                const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                if (!text) continue;
                if (text.length > 220) continue;
                pieces.push(text);
                if (pieces.join(' ').length > 3000) break;
              }
              return pieces.join(' ');
            }
            """
        )
    except Exception:
        return ""


async def _safe_viewport_elements(page, max_elements: int) -> list[dict]:
    try:
        return await page.evaluate(
            """
            (maxElements) => {
              const vw = window.innerWidth || document.documentElement.clientWidth || 0;
              const vh = window.innerHeight || document.documentElement.clientHeight || 0;
              const candidates = Array.from(document.querySelectorAll(
                'a, button, input, textarea, select, [contenteditable="true"], [role], h1, h2, h3, p, li, code, pre, article, main, section'
              ));
              function region(rect) {
                const cx = rect.left + rect.width / 2;
                const cy = rect.top + rect.height / 2;
                const vertical = cy < vh * 0.25 ? 'top' : (cy > vh * 0.75 ? 'bottom' : 'middle');
                const horizontal = cx < vw * 0.33 ? 'left' : (cx > vw * 0.66 ? 'right' : 'center');
                return `${vertical}-${horizontal}`;
              }
              function roleFor(el) {
                const explicit = el.getAttribute('role');
                if (explicit) return explicit;
                const tag = el.tagName.toLowerCase();
                if (tag === 'a') return 'link';
                if (tag === 'button') return 'button';
                if (tag === 'input') {
                  const type = (el.getAttribute('type') || 'text').toLowerCase();
                  if (['button', 'submit', 'reset', 'checkbox', 'radio'].includes(type)) return type;
                  return 'textbox';
                }
                if (tag === 'textarea') return 'textbox';
                if (tag === 'select') return 'select';
                if (el.isContentEditable) return 'textbox';
                if (/^h[1-3]$/.test(tag)) return 'heading';
                if (tag === 'pre' || tag === 'code') return 'code';
                return tag;
              }
              function labelFor(el) {
                const explicit = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
                if (explicit) return explicit;
                const tag = el.tagName.toLowerCase();
                if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                  const id = el.getAttribute('id');
                  if (id) {
                    const label = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                    if (label) {
                      const labelText = (label.innerText || label.textContent || '').replace(/\\s+/g, ' ').trim();
                      if (labelText) return labelText;
                    }
                  }
                  return (el.getAttribute('placeholder') || el.getAttribute('name') || '').trim();
                }
                return '';
              }
              function textFor(el) {
                const label = labelFor(el);
                const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                return (text || label || roleFor(el)).slice(0, 180);
              }
              function isTypeable(el) {
                const tag = el.tagName.toLowerCase();
                const type = (el.getAttribute('type') || 'text').toLowerCase();
                return el.isContentEditable || tag === 'textarea' || tag === 'select' || (tag === 'input' && !['button', 'submit', 'reset', 'checkbox', 'radio', 'hidden'].includes(type));
              }
              function isClickable(el) {
                const tag = el.tagName.toLowerCase();
                const role = (el.getAttribute('role') || '').toLowerCase();
                const cursor = window.getComputedStyle(el).cursor;
                return tag === 'a' || tag === 'button' || ['button', 'link', 'tab', 'menuitem', 'checkbox', 'radio'].includes(role) || cursor === 'pointer' || typeof el.onclick === 'function';
              }
              function affordancesFor(el) {
                const role = roleFor(el);
                const tag = el.tagName.toLowerCase();
                const out = [];
                if (isClickable(el)) out.push('click');
                if (isTypeable(el)) out.push('type');
                if (tag === 'a' || role === 'link') out.push('navigate');
                if (/^h[1-3]$/.test(tag) || tag === 'p' || tag === 'li' || tag === 'code' || tag === 'pre') out.push('read');
                return Array.from(new Set(out));
              }
              function scoreFor(role, affordances, text, rect) {
                let score = 0;
                const lowered = text.toLowerCase();
                if (affordances.includes('type')) score += 65;
                if (affordances.includes('click')) score += 42;
                if (affordances.includes('navigate')) score += 24;
                if (role === 'heading') score += 68;
                if (role === 'code') score += 50;
                if (role === 'p') score += 46;
                if (role === 'li') score += 28;
                if (/\\breadme\\b|readme\\.md|quickstart|install|installation|example|demo|docs|documentation|homepage|about/.test(lowered)) score += 90;
                if (/\\bstar\\b|\\bfork\\b|\\bbranch\\b|\\bbranches\\b|\\btags?\\b|\\bcommits?\\b|sponsor|go to file|pull requests?|security and quality|insights|actions|projects|issues/.test(lowered)) score -= 70;
                if (rect.top < 120 && affordances.includes('click') && !/readme|docs|demo|install|example|homepage|about/.test(lowered)) score -= 45;
                if (text.length > 110) score -= 12;
                if (rect.top < 0 || rect.bottom > vh) score -= 15;
                return score;
              }
              function selectorFor(el, text) {
                const tag = el.tagName.toLowerCase();
                if (el.id) return `css=#${CSS.escape(el.id)}`;
                if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                  const name = el.getAttribute('name');
                  if (name) return `css=${tag}[name=${JSON.stringify(name)}]`;
                  const placeholder = el.getAttribute('placeholder');
                  if (placeholder) return `css=${tag}[placeholder=${JSON.stringify(placeholder)}]`;
                }
                if (tag === 'a' || tag === 'button') return `text=${text.slice(0, 80)}`;
                return `text=${text.slice(0, 80)}`;
              }
              const byText = new Map();
              for (const el of candidates) {
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none') continue;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                if (rect.bottom < 0 || rect.right < 0 || rect.top > vh || rect.left > vw) continue;
                const text = textFor(el);
                if (!text || text.length > 180) continue;
                const role = roleFor(el);
                const affordances = affordancesFor(el);
                if (['main', 'article', 'section'].includes(role) && affordances.length === 0) continue;
                const selector = selectorFor(el, text);
                const score = scoreFor(role, affordances, text, rect);
                const key = text.toLowerCase();
                const item = {
                  role,
                  text,
                  selector,
                  region: region(rect),
                  tag: el.tagName.toLowerCase(),
                  affordances,
                  x: Math.round(rect.left),
                  y: Math.round(rect.top),
                  width: Math.round(rect.width),
                  height: Math.round(rect.height),
                  href: el.href || undefined,
                  score,
                };
                const existing = byText.get(key);
                if (!existing || item.score > existing.score) byText.set(key, item);
              }
              return Array.from(byText.values())
                .sort((a, b) => b.score - a.score)
                .slice(0, maxElements)
                .map(({score, ...item}, idx) => ({index: idx + 1, ...item}));
            }
            """,
            max_elements,
        )
    except Exception:
        return []


async def _safe_button_texts(page, max_buttons: int) -> list[str]:
    try:
        return await page.locator("button, [role='button'], input[type='button'], input[type='submit']").evaluate_all(
            """
            (nodes, maxButtons) => nodes
              .map((node) => {
                if (node instanceof HTMLInputElement) return node.value || node.getAttribute("aria-label") || "";
                return node.innerText || node.textContent || node.getAttribute("aria-label") || "";
              })
              .map((text) => text.replace(/\\s+/g, " ").trim())
              .filter(Boolean)
              .slice(0, maxButtons)
            """,
            max_buttons,
        )
    except Exception:
        return []


async def _safe_scroll_state(page) -> dict[str, object]:
    try:
        return await page.evaluate(
            """
            () => {
              const doc = document.documentElement;
              const body = document.body || doc;
              const viewportWidth = window.innerWidth || doc.clientWidth || 0;
              const viewportHeight = window.innerHeight || doc.clientHeight || 0;
              const scrollX = Math.max(0, Math.round(window.scrollX || doc.scrollLeft || body.scrollLeft || 0));
              const scrollY = Math.max(0, Math.round(window.scrollY || doc.scrollTop || body.scrollTop || 0));
              const scrollWidth = Math.max(doc.scrollWidth || 0, body.scrollWidth || 0, viewportWidth);
              const scrollHeight = Math.max(doc.scrollHeight || 0, body.scrollHeight || 0, viewportHeight);
              const maxScrollX = Math.max(0, scrollWidth - viewportWidth);
              const maxScrollY = Math.max(0, scrollHeight - viewportHeight);
              const pixelsAbove = Math.min(scrollY, maxScrollY);
              const pixelsBelow = Math.max(0, maxScrollY - scrollY);
              const pagesAbove = viewportHeight > 0 ? pixelsAbove / viewportHeight : 0;
              const pagesBelow = viewportHeight > 0 ? pixelsBelow / viewportHeight : 0;
              return {
                scroll_x: scrollX,
                scroll_y: scrollY,
                viewport_width: Math.round(viewportWidth),
                viewport_height: Math.round(viewportHeight),
                scroll_width: Math.round(scrollWidth),
                scroll_height: Math.round(scrollHeight),
                pixels_above: Math.round(pixelsAbove),
                pixels_below: Math.round(pixelsBelow),
                pages_above: Math.round(pagesAbove * 100) / 100,
                pages_below: Math.round(pagesBelow * 100) / 100,
                vertical_percent: maxScrollY > 0 ? Math.round((scrollY / maxScrollY) * 1000) / 10 : 0,
                can_scroll_up: scrollY > 2,
                can_scroll_down: pixelsBelow > 2,
              };
            }
            """
        )
    except Exception:
        return {}


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _truncate(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[: max(0, max_chars - 1)].rstrip() + "..."


def _limit_unique(values, limit: int) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(value)
        if len(items) >= limit:
            break
    return items
