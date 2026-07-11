"""Compact page scouting for the browser director."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .browser_director import (
    PageSnapshot,
    RepoActivity,
    RepoAnchor,
    RepoFileTreeEntry,
    RepoMap,
)


# Top-level names that flip `has_docs_folder` / `has_examples_folder`.
# Lowercased match. GitHub's convention varies — some repos use `docs/`,
# some `doc/`, some `documentation/`. Same for examples.
_DOCS_FOLDER_NAMES: frozenset[str] = frozenset({"docs", "doc", "documentation"})
_EXAMPLES_FOLDER_NAMES: frozenset[str] = frozenset({
    "examples", "example", "samples", "sample", "demos", "demo",
})

# Common package/manifest files. Lowercased exact match. These surface
# the install method without the host having to read the README first
# ("this is a uv project", "this is npm", "this is cargo").
_PACKAGE_FILE_NAMES: frozenset[str] = frozenset({
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "poetry.lock", "uv.lock", "pipfile", "pipfile.lock",
    "cargo.toml", "cargo.lock",
    "go.mod", "go.sum",
    "gemfile", "gemfile.lock",
    "composer.json", "composer.lock",
    "build.gradle", "build.gradle.kts", "pom.xml",
    "dockerfile",
    "tsconfig.json",
})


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
    trending_map = await _safe_trending_map(page, limits)
    return PageSnapshot(
        url=str(page.url),
        title=_clean_text(title),
        visible_text=_truncate(_clean_text(visible_text), limits.max_text_chars),
        viewport_text=_truncate(_clean_text(viewport_text), limits.max_viewport_text_chars),
        viewport_elements=tuple(viewport_elements),
        scroll_state=scroll_state,
        visible_buttons=tuple(_limit_unique((_clean_text(button) for button in buttons), limits.max_buttons)),
        repo_map=repo_map,
        trending_map=trending_map,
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
                  let id = (h.getAttribute('id') || '').trim();
                  if (!id && h.parentElement) {
                    // GitHub renders <div.markdown-heading><h2>…</h2><a.anchor
                    // id="user-content-…"></a></div> — the stable id is on the
                    // SIBLING anchor, NOT the <h2>. Verified across 6 live repos
                    // (0/81 headings had an own id; all resolved via the sibling),
                    // so without this the README heading scroll_to_anchor cues
                    // fall back to a weak first-match text= selector.
                    const anchor = h.parentElement.querySelector('a.anchor[id], a[id]');
                    if (anchor) id = (anchor.getAttribute('id') || '').trim();
                  }
                  let selector = id ? ('css=#' + CSS.escape(id)) : ('text=' + label);
                  headings.push({
                    label: label,
                    tag: h.tagName.toLowerCase(),
                    selector: selector,
                  });
                }
              }
              // File tree top-level entries. GitHub renders the file tree
              // as a table with rows; each row has an aria-label like
              // "examples, (Directory)" or "package.json, (File)". We
              // scrape this so the host can SEE what's available without
              // narrating invented files. Bounded to 30 entries.
              const fileTree = [];
              const rowSelectors = [
                'table[aria-labelledby] tr.react-directory-row',
                'div[role="grid"] div[role="row"]',
                'table.react-directory-show-tree-table tbody tr',
              ];
              let rows = [];
              for (const sel of rowSelectors) {
                rows = document.querySelectorAll(sel);
                if (rows.length > 0) break;
              }
              for (const row of rows) {
                if (fileTree.length >= 30) break;
                const aria = (row.getAttribute('aria-label') || '').trim();
                // Format: "<name>, (Directory)" or "<name>, (File)"
                const m = aria.match(/^(.+?),\s*\((Directory|File)\)/i);
                if (m) {
                  fileTree.push({ name: m[1].trim(), kind: m[2].toLowerCase() === 'directory' ? 'dir' : 'file' });
                  continue;
                }
                // Fallback: find a link with class involving "Link" inside the row
                const linkEl = row.querySelector('a[title], a.Link--primary, a[aria-label]');
                if (linkEl) {
                  const name = cleanText(linkEl.getAttribute('title') || linkEl.textContent || '');
                  // Try to guess kind from SVG aria-label
                  const svg = row.querySelector('svg[aria-label]');
                  // NB: `|| ''` must be OUTSIDE the `&&` — when the row has no
                  // svg[aria-label], `(svg && X)` is null and `null.toLowerCase()`
                  // throws, which aborted the ENTIRE repo_map extraction (→
                  // repo_map=None → is_repo=False) on real repos. Verified live.
                  const svgAria = ((svg && svg.getAttribute('aria-label')) || '').toLowerCase();
                  let kind = 'file';
                  if (svgAria.includes('directory') || svgAria.includes('folder')) kind = 'dir';
                  if (name) fileTree.push({ name: name, kind: kind });
                }
              }
              // Activity / maintenance signals from the right sidebar.
              // GitHub's repo root has "X commits", "Y releases",
              // "Issues N", "Pull requests M". We grab visible counts.
              //
              // 2026-05-28 fix: the old version `a[href*="/issues"]` matched
              // EVERY link with "/issues" in href — including inline links
              // to specific issues like `/owner/repo/issues/1` (text "Issue
              // 1: Foo"). Regex picked up "1" → activity.open_issues_text="1"
              // when ruff actually has 1.3k issues. The LLM narrated "exactly
              // 1 open issue" three runs in a row. Fix prefers the repo's
              // nav tab and reads the official `.Counter` element (with
              // its `title` attribute carrying the full number, e.g.
              // "1,344" for displayed "1.3k").
              function findCount(label) {
                const labelLower = label.toLowerCase();
                // 1. Try the repo header tab nav — these are the canonical
                //    counters that match what's shown to a human user.
                const tabSelectors = [
                  'nav a[role="tab"]',
                  'a.UnderlineNav-item',
                  '[data-view-component] a[href]',
                ];
                for (const sel of tabSelectors) {
                  const links = document.querySelectorAll(sel);
                  for (const l of links) {
                    const href = (l.getAttribute('href') || '').toLowerCase();
                    // Match the tab's own path, NOT a deep link.
                    if (!(href.endsWith('/' + labelLower) || href.endsWith('/' + labelLower + '/') ||
                          href.includes('/' + labelLower + '?'))) {
                      continue;
                    }
                    // The .Counter span carries the rounded text ("1.3k")
                    // and a `title` attribute with the full number ("1,344").
                    const counter = l.querySelector('.Counter, span[title], [data-view-component="true"] span[title]');
                    if (counter) {
                      const title = counter.getAttribute('title');
                      if (title && /\d/.test(title)) return title.replace(/,/g, '');
                      const txt = cleanText(counter.innerText || counter.textContent);
                      if (txt && /\d/.test(txt)) return txt;
                    }
                  }
                }
                // 2. Fallback: scan all anchors with /<label> in href, but
                //    SKIP deep links to specific items (e.g., /issues/123).
                //    The first remaining candidate's numeric token wins.
                const fallback = document.querySelectorAll('a[href*="/' + labelLower + '"]');
                for (const l of fallback) {
                  const href = (l.getAttribute('href') || '').toLowerCase();
                  // Skip links to specific items like /issues/123, /pulls/45,
                  // /releases/tag/foo — they're not the count tab.
                  if (new RegExp('/' + labelLower + '/').test(href)) continue;
                  const t = cleanText(l.innerText || l.textContent);
                  const m = t.match(/(\d[\d,.]*[kKmM]?)/);
                  if (m) return m[1].replace(/,/g, '');
                }
                return null;
              }
              const activity = {
                last_commit_text: null,
                open_issues_text: findCount('issues'),
                open_prs_text: findCount('pulls'),
                releases_text: null,
              };
              // Last commit text: look for an element marked relative-time
              // near the file tree header.
              const relTime = document.querySelector('relative-time, time-ago, time[datetime]');
              if (relTime) {
                activity.last_commit_text = cleanText(relTime.innerText || relTime.textContent);
              }
              // Releases count
              const relCount = findCount('releases');
              if (relCount) activity.releases_text = relCount;
              return {
                about: about,
                homepage: homepage,
                readme_root_selector: readmeRootSelector,
                headings: headings,
                file_tree: fileTree,
                activity: activity,
              };
            }
            """,
            limits.max_repo_headings,
        )
    except Exception:
        return None

    anchors: list[RepoAnchor] = []
    file_tree_entries: list[RepoFileTreeEntry] = []
    has_docs_folder = False
    has_examples_folder = False
    package_files: list[str] = []
    activity_obj: RepoActivity | None = None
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

        # File tree → derived signals. Lowercased name match against
        # canonical sets (see _DOCS_FOLDER_NAMES etc. at module top).
        # NB: the loop variable is `entry_name` — NOT `name` — because
        # the outer `name` carries the repo identity ("foo/bar" → "bar").
        # An earlier draft shadowed it and `RepoMap.name` ended up as
        # the last file-tree entry. Don't do that again.
        for entry in raw.get("file_tree") or []:
            entry_name = str((entry or {}).get("name") or "").strip()
            entry_kind = str((entry or {}).get("kind") or "").strip().lower()
            if not entry_name or entry_kind not in {"dir", "file"}:
                continue
            file_tree_entries.append(RepoFileTreeEntry(name=entry_name, kind=entry_kind))
            lname = entry_name.lower()
            if entry_kind == "dir" and lname in _DOCS_FOLDER_NAMES:
                has_docs_folder = True
            if entry_kind == "dir" and lname in _EXAMPLES_FOLDER_NAMES:
                has_examples_folder = True
            if entry_kind == "file" and lname in _PACKAGE_FILE_NAMES:
                package_files.append(entry_name)

        # Activity sidebar — defensive: all subfields are optional.
        activity_raw = raw.get("activity") or {}
        if isinstance(activity_raw, dict):
            last_commit = _string_or_none(activity_raw.get("last_commit_text"), 60)
            open_issues = _string_or_none(activity_raw.get("open_issues_text"), 20)
            open_prs = _string_or_none(activity_raw.get("open_prs_text"), 20)
            releases = _string_or_none(activity_raw.get("releases_text"), 20)
            if any((last_commit, open_issues, open_prs, releases)):
                activity_obj = RepoActivity(
                    last_commit_text=last_commit,
                    open_issues_text=open_issues,
                    open_prs_text=open_prs,
                    releases_text=releases,
                )

        return RepoMap(
            owner=owner,
            name=name,
            about=str(about)[:200] if about else None,
            homepage_url=str(homepage) if homepage else None,
            anchors=tuple(anchors),
            file_tree=tuple(file_tree_entries),
            has_docs_folder=has_docs_folder,
            has_examples_folder=has_examples_folder,
            package_files=tuple(package_files),
            activity=activity_obj,
        )
    return None


async def _safe_trending_map(page, limits: ScoutLimits) -> "TrendingMap | None":
    """Extract a TrendingMap from github.com/trending.

    Returns None for any non-trending URL or on any extraction error. The
    period (today/weekly/monthly) is read from the `since` query string;
    `today` is the GitHub default. The selector form mirrors the
    href-ends-with shape used by `_visible_link_target_for_url` so the
    director can swap a navigate cue for a click on the visible card.
    """
    from .trending_map import TrendingEntry, TrendingMap

    url = str(page.url)
    if "github.com/trending" not in url:
        return None

    # `since=weekly` / `since=monthly` show up in the URL when the user
    # switches the time filter on the page. Default GitHub UX is "today".
    if "since=weekly" in url:
        period = "weekly"
    elif "since=monthly" in url:
        period = "monthly"
    else:
        period = "today"

    try:
        raw = await page.evaluate(
            r"""
            () => {
              function clean(s) { return (s || '').replace(/\s+/g, ' ').trim(); }
              const out = [];
              const rows = document.querySelectorAll('article.Box-row');
              rows.forEach((row, idx) => {
                const link = row.querySelector('h2 a, h1 a');
                if (!link) return;
                const href = link.getAttribute('href') || '';
                if (!href.startsWith('/')) return;
                const path = href.replace(/^\/+/, '');
                const parts = path.split('/');
                if (parts.length < 2) return;
                const slug = parts[0] + '/' + parts[1];
                const desc = row.querySelector('p.col-9, p.col-9.color-fg-muted');
                const lang = row.querySelector('[itemprop="programmingLanguage"]');
                out.push({
                  repo_slug: slug,
                  repo_url: 'https://github.com/' + slug,
                  headline_text: clean(link.innerText || link.textContent || slug),
                  description: clean(desc ? (desc.innerText || desc.textContent) : ''),
                  rank: idx + 1,
                  language: lang ? clean(lang.innerText || lang.textContent) : null,
                });
              });
              return out;
            }
            """,
        )
    except Exception:  # noqa: BLE001 - scout must never crash the snapshot
        return None

    if not isinstance(raw, list):
        return TrendingMap(entries=(), period=period, source_url=url)

    entries: list[TrendingEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("repo_slug") or "").strip()
        if "/" not in slug:
            continue
        entries.append(
            TrendingEntry(
                repo_slug=slug,
                repo_url=str(item.get("repo_url") or f"https://github.com/{slug}"),
                headline_text=str(item.get("headline_text") or slug),
                description=str(item.get("description") or "").strip(),
                selector=f'css=a[href$="/{slug}"]',
                rank=int(item.get("rank") or (len(entries) + 1)),
                language=(str(item["language"]).strip() if item.get("language") else None),
            )
        )
    return TrendingMap(entries=tuple(entries), period=period, source_url=url)


def _string_or_none(value: object, cap: int) -> str | None:
    """Coerce JS string-or-null into a bounded Python str | None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value[:cap]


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
              // Pre-identify the project's About-sidebar homepage link. The
              // off-site URL is what the narration usually means when it says
              // "Homepage link is right there" / "open the demo". Without
              // this, the LLM tries to author `click element:N` on a name
              // that doesn't match any indexed element and picks the wrong
              // one (in one live trace, it picked element:6 Readme instead).
              // We rewrite this element's text to a self-describing label so
              // the LLM has an unambiguous handle, and boost its score so it
              // always lands in the top-N visible_elements.
              const projectHomepageEl = document.querySelector(
                'div.BorderGrid-cell a[href][rel*="nofollow"], a[href][role="link"][rel*="nofollow"]'
              );
              const projectHomepageHref = (projectHomepageEl && projectHomepageEl.getAttribute('href')) || '';
              let projectHomepageHost = '';
              if (projectHomepageHref) {
                try { projectHomepageHost = new URL(projectHomepageHref, document.baseURI).host || ''; } catch (e) {}
              }
              // GitHub's top-left site logo carries aria-label="Homepage" and
              // href="https://github.com/" — same word, completely different
              // target. We bury it so it stops competing with the real one.
              function isSiteHomeLogo(el) {
                const label = ((el.getAttribute && el.getAttribute('aria-label')) || '').trim().toLowerCase();
                if (label !== 'homepage') return false;
                // Use el.href (the resolved absolute URL) not getAttribute('href'):
                // GitHub renders the site logo as <a href="/" aria-label="Homepage">,
                // so the literal attribute is just "/". The resolved property gives
                // us the absolute URL we can compare against.
                const href = (el.href || '').trim();
                return href === 'https://github.com/' || href === 'https://github.com'
                  || href === 'http://github.com/' || href === 'http://github.com';
              }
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
                // owner/repo and owner / repo patterns are high-signal
                // click targets — they're the repo cards on trending,
                // search results, org pages. Without this boost they tie
                // at score 66 with star-count chips ("89.5k"), language
                // tags ("chrome"), and "Star" buttons; on dense pages
                // (search results) several repo cards get pushed below
                // the top-32 cap. +25 lifts them clear of that noise.
                if (/^[\\w.-]+\\s*\\/\\s*[\\w.-]+$/.test(text) && affordances.includes('navigate')) score += 25;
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
                const rawText = textFor(el);
                if (!rawText || rawText.length > 180) continue;
                const role = roleFor(el);
                const affordances = affordancesFor(el);
                if (['main', 'article', 'section'].includes(role) && affordances.length === 0) continue;
                // Rewrite the project homepage link's label so the LLM gets
                // a clear textual handle. Score boost is below.
                const isProjectHomepage = (el === projectHomepageEl) && projectHomepageHref;
                const text = isProjectHomepage
                  ? ('Project homepage: ' + (projectHomepageHost || projectHomepageHref)).slice(0, 180)
                  : rawText;
                const selector = isProjectHomepage
                  ? ('css=' + (projectHomepageEl.id
                      ? '#' + CSS.escape(projectHomepageEl.id)
                      : 'a[href=' + JSON.stringify(projectHomepageHref) + ']'))
                  : selectorFor(el, text);
                let score = scoreFor(role, affordances, text, rect);
                if (isProjectHomepage) score += 200;
                if (isSiteHomeLogo(el)) score -= 300;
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
                // Dedup-by-text: when two elements share the same
                // text, prefer the click/navigate-capable one over a
                // read-only one. This catches the common pattern
                //   <h2><a href="/owner/repo">owner / repo</a></h2>
                // where both H2 and A have the same inner text. By
                // pure score the H2 (heading +68) beat the A (click
                // +42, navigate +24 = 66) by 2 points, so the read-
                // only heading won and the actionable anchor was
                // dropped from visible_elements. Result: scout-
                // handoff couldn't find a matching visible link and
                // fell through to a `navigate` cue when it should
                // have clicked the visible repo title.
                const isActionable = (it) => Array.isArray(it.affordances)
                  && (it.affordances.includes('click') || it.affordances.includes('navigate'));
                const existing = byText.get(key);
                if (!existing) {
                  byText.set(key, item);
                } else {
                  const newActionable = isActionable(item);
                  const oldActionable = isActionable(existing);
                  if (newActionable && !oldActionable) {
                    byText.set(key, item);
                  } else if (oldActionable && !newActionable) {
                    // keep existing — actionable beats read-only
                  } else if (item.score > existing.score) {
                    byText.set(key, item);
                  }
                }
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
