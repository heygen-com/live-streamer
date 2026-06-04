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

import asyncio
import os
import re
import urllib.parse

from .browser_director import PageSnapshot, RepoActivity, RepoAnchor
from .browser_scout import ScoutLimits, snapshot_page
from .cues import BrowserCue
from .link_peek import LinkPeek, peek_link
from .trending_map import TrendingMap

logger = logging.getLogger(__name__)


# Episode capture reads a larger slice of the page than the reactive
# scout's per-scene defaults — the author needs the whole README, not a
# 4k-char fold. (Landmine #4: these must be PASSED to snapshot_page;
# defining them is not enough.)
# Bumped 12_000 → 24_000 (operator feedback 2026-05-28): the previous
# cap let the LLM see only ~50% of a real README (e.g., ruff is 25k
# chars). With selective-stops behavior, the LLM needs to see the
# WHOLE README to choose which 3-5 sections are roast-worthy.
# 2026-06-03: raised so the LLM sees the WHOLE README/page, not a cut-off one.
# Cost is not the constraint; a truncated README at 24k chars was hiding the
# bottom of long repos (MOSS-TTS hit the cap exactly → its tail was cut).
EPISODE_CAPTURE_MAX_TEXT_CHARS = 60_000
EPISODE_CAPTURE_MAX_REPO_HEADINGS = 24
# Clean README extraction budget — the README article innerText, which
# excludes nav/sidebar/footer chrome that full-body text includes. Big enough
# that essentially no real README is truncated (≈20k tokens worst case).
EPISODE_README_CHAR_BUDGET = 80_000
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
    kind: str  # "heading" | "code" | "link" | "image" | "video" | "paragraph"
    text: str
    selector: str
    section_id: str | None = None
    y_offset: float = 0.0
    peek: LinkPeek | None = None    # populated for curiosity-matched links


@dataclass(frozen=True)
class SourceFile:
    """One fetched source file the host roasts and the avatar opens (2026-06-01).

    `path` is the repo-relative path ("src/main.py"); `text` is the fetched
    source (truncated to the byte cap); `blob_url` is the
    github.com/<owner>/<repo>/blob/<branch>/<path> page the avatar navigates to
    and points at; `lines` is the raw line count (for the author's context)."""

    path: str
    text: str
    blob_url: str
    lines: int


@dataclass(frozen=True)
class EvidenceBundle:
    """Everything the episode author plans from — one navigation's worth."""

    repo_url: str
    snapshot: PageSnapshot
    readme_text: str
    outline: tuple[OutlineEntry, ...]
    # 2026-06-01: actual SOURCE of a few key files, fetched via
    # raw.githubusercontent.com behind compile-ahead. Empty when the fetch
    # failed or yielded nothing — the episode degrades to README-only review.
    source_files: tuple[SourceFile, ...] = ()

    @property
    def is_repo(self) -> bool:
        return self.snapshot.repo_map is not None

    @property
    def blocked_reason(self) -> str | None:
        """Non-None when the captured page is a rate-limit / bot-challenge /
        error page rather than a real repo — see blocked_page_reason()."""
        return blocked_page_reason(self.snapshot)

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


# ── Blocked-page sentinel (2026-06-04) ──────────────────────────────────────
# Over a multi-day run, GitHub's ~60 req/hr unauthenticated rate limit or a
# Cloudflare bot-challenge is near-certain. Those pages are BRIGHT, so the OBS
# black-frame watchdog can't catch them, and the host would otherwise narrate a
# "rate limit exceeded" screen as if it were a repo (verified gap). Most are
# already caught by `is_repo` (no repo_map parses), but that path is SILENT —
# this adds a named reason so the loop can ALERT and skip authoring.
#
# Precision over recall: we match only UNAMBIGUOUS block-page strings, and only
# against the page TITLE + a short list of full-sentence phrases — NEVER the
# README body — so a repo that is literally ABOUT rate-limiting (e.g.
# `express-rate-limit`) is not a false positive. A rare false skip just moves to
# the next repo; a missed block is the costly direction, but these strings don't
# appear on healthy repo pages.
_BLOCKED_TITLE_MARKERS: tuple[tuple[str, str], ...] = (
    ("cloudflare_challenge", "just a moment"),
    ("cloudflare_challenge", "attention required! | cloudflare"),
    ("bot_check", "checking your browser"),
    ("github_abuse", "whoa there"),
)
_BLOCKED_TEXT_PHRASES: tuple[tuple[str, str], ...] = (
    ("cloudflare_challenge", "verify you are human"),
    ("cloudflare_challenge", "enable javascript and cookies to continue"),
    ("bot_check", "checking your browser before accessing"),
    ("github_rate_limit", "you have exceeded a secondary rate limit"),
    ("github_rate_limit", "have triggered an abuse detection mechanism"),
    ("github_rate_limit", "api rate limit exceeded for"),
    ("github_404", "this is not the web page you are looking for"),
)


def blocked_page_reason(snapshot) -> str | None:
    """Return a short reason string when `snapshot` looks like a rate-limit /
    bot-challenge / error page rather than a real repo, else None.

    Scans the page TITLE first (high precision — a real repo's title is
    "owner/repo: ... · GitHub", never these), then a short list of
    full-sentence phrases in the visible text. Deliberately ignores the README
    body to avoid flagging repos that discuss rate limiting / bot detection.
    """
    title = (getattr(snapshot, "title", "") or "").lower()
    for reason, marker in _BLOCKED_TITLE_MARKERS:
        if marker in title:
            return reason
    text = (getattr(snapshot, "visible_text", "") or "").lower()
    for reason, phrase in _BLOCKED_TEXT_PHRASES:
        if phrase in text:
            return reason
    return None


CURIOSITY_KEYWORDS: frozenset[str] = frozenset({
    # The original 11 keywords — strongest curiosity signals. Homepages +
    # demos + playgrounds are the canonical "go SEE the product" links.
    #
    # 2026-05-28: We briefly broadened this to 27 keywords (added docs /
    # documentation / guide / tutorial / examples / showcase / etc.) on the
    # theory that visit_link would benefit from more candidate links. In
    # practice the broader heuristic caused more outline links to be peeked
    # (combined with EPISODE_MAX_PEEKS_PER_BUNDLE bumped 5 → 8), which
    # added ~1,200 chars to the author user payload per call. That extra
    # context pushed the LLM's first-scene latency from ~10s into the
    # 60-second timeout zone on roughly half the runs. Reverted to the
    # original 11 — the 08:35 run that did 11 episodes back-to-back with
    # zero LLM timeouts used exactly this set.
    "homepage", "home page",
    "demo", "demos",
    "playground", "sandbox",
    "try", "try it", "try-it",
    "live", "live demo",
    "site", "website",
    "preview",
})


_HREF_IN_SELECTOR_RE = re.compile(r'href=(?:"([^"]+)"|\'([^\']+)\')')


def _extract_href_from_selector(selector: str) -> str:
    m = _HREF_IN_SELECTOR_RE.search(selector or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip()


def _is_curiosity_link(entry: OutlineEntry, *, homepage_url: str | None) -> bool:
    """True if this outline entry is a link worth pre-fetching."""
    if entry.kind != "link":
        return False
    text_lower = (entry.text or "").lower().strip()
    if not text_lower:
        return False
    if any(kw in text_lower for kw in CURIOSITY_KEYWORDS):
        return True
    # Also peek the explicit homepage URL if it appears as a link.
    if homepage_url and homepage_url in entry.selector:
        return True
    return False


# Cap how many curiosity links we actually httpx-fetch. The first
# document-order matches usually include homepage + demo + playground —
# the strongest signals.
#
# 2026-05-28: bumped to 8 then reverted to 5 the same day. Each peek
# attaches ~400 chars of summary to its outline entry, so 8 peeks adds
# ~3.2 KB to the author user payload. Combined with the broadened
# CURIOSITY_KEYWORDS (also reverted), that extra context pushed the
# LLM's first-scene latency past the 60-second timeout on roughly
# half the runs. The 08:35 11-episode-clean run used peeks=5; restoring
# the known-good value.
EPISODE_MAX_PEEKS_PER_BUNDLE = 5


async def _attach_peeks(
    outline: tuple[OutlineEntry, ...],
    *,
    homepage_url: str | None,
    max_concurrent: int = 5,
    max_peeks: int = EPISODE_MAX_PEEKS_PER_BUNDLE,
) -> tuple[OutlineEntry, ...]:
    """Pre-fetch curiosity-matched links concurrently; attach peek per entry.

    Selects up to `max_peeks` curiosity-matched outline entries in document
    order (top-of-README wins), fetches them in parallel under a bounded
    semaphore. Capping the count keeps the author payload focused — every
    additional peek is ~400 chars of summary + a title + a final_url, and
    too many displaces attention from the cue-density target.

    Each peek_link call itself has a 1s timeout cap so a slow host can't
    stall the whole capture.
    """
    sem = asyncio.Semaphore(max_concurrent)
    # Identify the document-order indices of curiosity-matched links, up to max_peeks.
    candidate_indices: list[int] = []
    for i, e in enumerate(outline):
        if not _is_curiosity_link(e, homepage_url=homepage_url):
            continue
        href = _extract_href_from_selector(e.selector)
        if not href or not href.startswith(("http://", "https://")):
            continue
        candidate_indices.append(i)
        if len(candidate_indices) >= max_peeks:
            break

    async def _peek_one(idx: int) -> tuple[int, LinkPeek | None]:
        href = _extract_href_from_selector(outline[idx].selector)
        async with sem:
            return idx, await peek_link(href)

    if not candidate_indices:
        return outline

    results = await asyncio.gather(*[_peek_one(i) for i in candidate_indices])
    attached: list[OutlineEntry] = list(outline)
    for idx, peek in results:
        if peek is not None:
            existing = attached[idx]
            attached[idx] = OutlineEntry(
                order=existing.order, kind=existing.kind, text=existing.text,
                selector=existing.selector, section_id=existing.section_id,
                y_offset=existing.y_offset, peek=peek,
            )
    return tuple(attached)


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


_OUTLINE_KINDS = frozenset({"heading", "code", "link", "image", "video", "paragraph"})

# Walk the rendered README block in DOCUMENT ORDER, capturing the
# structural points the author can reference. Each entry carries an
# absolute y (window.scrollY + rect.top) so the grounder can keep cues
# moving top-to-bottom, a live selector, and the nearest preceding heading
# id as section grouping. Headings resolve to css=#id via the SIBLING anchor
# GitHub renders (the <h2> itself has no id — verified live). Links use a
# stable css=a[href=...] selector, skip in-page (#…) TOC anchors, and are
# capped per section so a link-dense block can't starve later headings out
# of the budget. Block code (<pre>) gets a short text= handle. Images/GIFs
# (<img>) and demo videos (<video>) are captured too (2026-06-03) so the host
# can SHOW and react to screenshots/diagrams/demos instead of skipping them —
# images key off ALT text (GitHub camo rewrites src per-load), badges skipped,
# per-section capped.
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
  const MAX_IMAGES_PER_SECTION = 4;
  let currentSection = 'readme-root';
  let headingIdx = 0;
  let linksInSection = 0;
  let imagesInSection = 0;
  const walker = document.createTreeWalker(block, NodeFilter.SHOW_ELEMENT);
  let node = walker.currentNode;
  while (node && out.length < maxEntries) {
    const tag = node.tagName ? node.tagName.toLowerCase() : '';
    const rect = node.getBoundingClientRect ? node.getBoundingClientRect() : null;
    const y = rect ? Math.round(window.scrollY + rect.top) : 0;
    if (/^h[1-3]$/.test(tag)) {
      headingIdx += 1;
      linksInSection = 0;  // reset the per-section link budget
      imagesInSection = 0;  // and the per-section image budget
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
    } else if (tag === 'img') {
      // Screenshots, diagrams, and animated GIFs (a GIF IS an <img>). GitHub
      // proxies external README images through camo and rewrites src per-load,
      // so src is NOT a stable selector — key off the ALT text, which survives
      // the rewrite. Skip badges (shields.io / tiny icons) — they flood the
      // outline like a link-dense block. A <picture> resolves to its inner
      // <img>, which the TreeWalker visits, so no separate <picture> branch.
      const src = (node.getAttribute('src') || node.currentSrc || node.src || '');
      const alt = clean(node.getAttribute('alt') || '');
      // Skip badges (they flood the outline like a link-dense block and read
      // as noise, not a "visual" worth showing). Common badge hosts by src AND
      // tell-tale alt patterns (Trendshift/version/build/license badges).
      const isBadge =
        /shields\.io|\/badge\/|badgen|img\.shields|trendshift|visitor-badge|badge\.fury|forthebadge|herokuapp\.com\/badge|app\.codecov|circleci\.com\/.*\.svg|travis-ci|hits\.|sourcerer|bestpractices/i.test(src) ||
        /\|\s*trendshift|\bbadge\b|build:\s|version:\s|license:\s|coverage:\s/i.test(alt) ||
        (rect && rect.height && rect.height < 24);
      if (alt && !isBadge && imagesInSection < MAX_IMAGES_PER_SECTION) {
        const isGif = /\.gif(\?|$)/i.test(src);
        out.push({
          kind: 'image',
          text: (isGif ? 'GIF: ' : 'image: ') + alt.slice(0, 80),
          selector: 'css=img[alt=' + JSON.stringify(alt.slice(0, 120)) + ']',
          section_id: currentSection, y: y,
        });
        imagesInSection += 1;
      }
    } else if (tag === 'video') {
      // GitHub user-uploaded demo videos render as a real <video> (no alt).
      // Use aria-label/title, else a generic label. Selector is the first
      // <video> (the grounder dedups, so multiples collapse) — coarse but lets
      // the host point at and react to the demo instead of skipping it.
      const vlabel = clean(node.getAttribute('aria-label') || node.getAttribute('title') || '') || 'demo video';
      out.push({ kind: 'video', text: 'video: ' + vlabel.slice(0, 80), selector: 'css=video', section_id: currentSection, y: y });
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


@dataclass(frozen=True)
class TrendingBundle:
    """One navigation's worth of github.com/trending evidence."""

    trending_url: str
    snapshot: PageSnapshot
    map: TrendingMap  # always present (may be empty); never None on the bundle


_TRENDING_URL = "https://github.com/trending"

# GitHub's /trending window is selected by the `since` query param. The
# scout's `_safe_trending_map` already reads this param back off the URL to
# stamp `TrendingMap.period`, so navigating to the right URL is all we need.
_TRENDING_PERIODS: dict[str, str] = {
    "today": _TRENDING_URL,
    "weekly": f"{_TRENDING_URL}?since=weekly",
    "monthly": f"{_TRENDING_URL}?since=monthly",
}


def _trending_url_for_period(period: str) -> tuple[str, str]:
    """Resolve (normalized_period, url) for a requested window.

    Unknown periods fall back to "today" rather than raising — the source
    ladder must never crash on a typo'd period string.
    """
    norm = (period or "today").strip().lower()
    url = _TRENDING_PERIODS.get(norm)
    if url is None:
        norm, url = "today", _TRENDING_URL
    return norm, url


# Per-language boards extend the source ladder (B): the default board ×
# today/weekly/monthly is only ~50 repos and exhausts in hours on a 7-day run.
# GitHub's URL slug differs from the casual token for a couple of languages.
_TRENDING_LANGUAGE_ALIASES = {"js": "javascript", "ts": "typescript"}
_DEFAULT_TRENDING_LANGUAGES = (
    "python", "js", "ts", "go", "rust", "java", "c++", "c", "ruby", "swift",
)
_TRENDING_WINDOWS = ("today", "weekly", "monthly")


def trending_languages_from_env() -> tuple[str, ...]:
    """Languages for the per-language rungs. `SHOWRUNNER_TRENDING_LANGUAGES` is a
    comma-separated override; default is the 10 popular languages above."""
    raw = os.environ.get("SHOWRUNNER_TRENDING_LANGUAGES")
    if raw is None:
        return _DEFAULT_TRENDING_LANGUAGES
    return tuple(t.strip() for t in raw.split(",") if t.strip())


def _trending_board_url(language: str | None, period: str) -> tuple[str, str]:
    """(normalized_period, full board URL). language=None → the default board;
    otherwise `/trending/{lang}` (alias-mapped + URL-encoded for `c++` etc.)."""
    norm = (period or "today").strip().lower()
    if norm not in _TRENDING_WINDOWS:
        norm = "today"
    if not language:
        base = _TRENDING_URL
    else:
        slug = _TRENDING_LANGUAGE_ALIASES.get(language.strip().lower(), language.strip().lower())
        base = f"{_TRENDING_URL}/{urllib.parse.quote(slug, safe='')}"
    return norm, (base if norm == "today" else f"{base}?since={norm}")


def trending_rungs(languages: "tuple[str, ...] | list[str] | None" = None) -> list[tuple[str | None, str]]:
    """Ordered source-ladder rungs as (language, period). The DEFAULT board's
    three windows come first (the freshest, broadest pool); per-language boards
    follow, fetched lazily only when the earlier rungs are exhausted. None ⇒
    env-configured languages."""
    langs = trending_languages_from_env() if languages is None else tuple(languages)
    rungs: list[tuple[str | None, str]] = [(None, p) for p in _TRENDING_WINDOWS]
    for lang in langs:
        for p in _TRENDING_WINDOWS:
            rungs.append((lang, p))
    return rungs


async def capture_trending(
    executor, period: str = "today", language: str | None = None,
) -> TrendingBundle:
    """Navigate (hidden) executor to a trending board and return its TrendingMap.

    `period` selects GitHub's window (today/weekly/monthly); `language` selects
    a per-language board (`/trending/{lang}`) — None is the default all-language
    board. An unknown period degrades to "today". The scout stamps
    `TrendingMap.period` AND `TrendingMap.source_url` from the URL it actually
    landed on, so the browse/pick transition can navigate back to the EXACT
    board the chosen repo came from (else the pick's click selector misses).

    Returns a `TrendingBundle` whose `.map` is always set — when the page
    yielded no entries, `.map.entries == ()` (caller decides whether to
    fall back). Never raises capture errors; relies on `_safe_trending_map`
    swallowing playwright failures.
    """
    norm_period, url = _trending_board_url(language, period)
    await executor.execute(BrowserCue(op="navigate", target=url))
    snapshot = await executor.snapshot()
    tm = snapshot.trending_map or TrendingMap(entries=(), period=norm_period, source_url=url)
    logger.info(
        "episode.capture_trending entries=%s period=%s language=%s url=%s",
        len(tm.entries), tm.period, language or "(all)", url,
    )
    return TrendingBundle(trending_url=url, snapshot=snapshot, map=tm)


# ─── Source-code capture (2026-06-01) ───────────────────────────────────────
# The show must review CODE, not just the README. We fetch a few key files'
# source via raw.githubusercontent.com — cheap, unauthenticated, and NOT
# subject to the GitHub API's 60/hr rate limit (raw.* is a CDN). All fetches
# run hidden, concurrent, and behind compile-ahead.
EPISODE_MAX_SOURCE_FILES = 3
# A couple of doc files (CONTRIBUTING/ARCHITECTURE/ROADMAP/docs/*.md) fetched
# ALONGSIDE the code, openable + citable as roast material (2026-06-01). Kept
# small so docs supplement code, not crowd it out.
EPISODE_MAX_DOC_FILES = 2
EPISODE_SOURCE_FETCH_TIMEOUT_SEC = 1.5
EPISODE_SOURCE_MAX_BYTES = 60_000

# LLM source-file selection (2026-06-01). The density/path scorer can't tell a
# repo's CORE package from a peripheral one — on remotion it picked
# packages/google-fonts/src/… (hundreds of generated font files) over the
# renderer/player. A heuristic can't judge centrality; the model can. We already
# fetch the full recursive tree (paths only, cheap), so we feed the LLM the
# FILTERED source paths and let it pick the 2-3 files a senior eng would open.
# Kept inside compile-ahead; _pick_candidates_from_tree stays the fallback.
EPISODE_LLM_SELECT_MAX_PATHS = 400   # ≤ this → send all source paths; else collapse to dirs first
EPISODE_LLM_SELECT_MAX_DIRS = 80     # dir-summary size for the collapse step
EPISODE_LLM_SELECT_TIMEOUT_SEC = 8.0  # whole selection (≤2 calls); on timeout → fallback

# Entry-point filenames worth opening first (any language), priority order.
_ENTRY_POINT_NAMES: tuple[str, ...] = (
    "main.py", "app.py", "cli.py", "__main__.py", "server.py", "run.py", "manage.py",
    "index.ts", "index.js", "index.tsx", "app.ts", "app.js", "server.ts", "server.js",
    "main.go", "main.rs", "lib.rs", "mod.rs", "main.c", "main.cpp", "main.java",
)
_SOURCE_EXTS: tuple[str, ...] = (
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".rb", ".java", ".kt",
    ".swift", ".c", ".cc", ".cpp", ".cs", ".scala", ".php", ".lua", ".ex",
)
# Speculative nested entry points to probe when the top-level tree is thin
# (raw is unmetered; a 404 just skips). Bounded so the fan-out stays small.
_NESTED_ENTRY_GUESSES: tuple[str, ...] = (
    "src/index.ts", "src/index.js", "src/main.py", "src/app.py", "src/cli.py",
    "src/main.rs", "src/lib.rs", "src/main.go", "cmd/main.go", "lib/index.js",
)


def _pick_source_candidates(file_tree) -> list[str]:
    """Repo-relative paths worth roasting, from the TOP-LEVEL file tree
    (RepoFileTreeEntry carries name+kind only — no subdir paths). Priority:
    entry-point names, then one test file, then any other source file."""
    files = [e.name for e in (file_tree or ()) if getattr(e, "kind", "") == "file"]
    low = {f.lower(): f for f in files}
    picked: list[str] = []

    def _add(name: str) -> None:
        if name and name not in picked:
            picked.append(name)

    for ep in _ENTRY_POINT_NAMES:
        if ep.lower() in low:
            _add(low[ep.lower()])
    for f in files:  # one top-level test file
        fl = f.lower()
        if ("test" in fl or "spec" in fl) and any(fl.endswith(x) for x in _SOURCE_EXTS):
            _add(f)
            break
    for f in files:  # any remaining source file
        if any(f.lower().endswith(x) for x in _SOURCE_EXTS):
            _add(f)
    return picked


async def _raw_get(url: str, timeout_sec: float, max_bytes: int) -> str | None:
    """GET `url`, return decoded text on a 200 within budget, else None. Never
    raises (mirrors link_peek). Used for raw.githubusercontent.com source AND
    the api.github.com trees call. For api.github.com a GITHUB_TOKEN env (if
    set) is sent as a bearer token, raising the rate limit from 60/hr to
    5000/hr — recommended for 24/7 but optional (raw.* fetches are unmetered)."""
    import httpx
    headers: dict[str, str] = {}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers or None)
            if resp.status_code != 200:
                return None
            data = resp.content[:max_bytes]
            return data.decode("utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001 — source fetch is best-effort
        logger.debug("episode.source_get_failed url=%s error=%s", url, str(e)[:120])
        return None


# ─── Recursive repo tree (2026-06-01, issue 1) ──────────────────────────────
# Top-level + src/ guesses miss nested/monorepo/notebook layouts (godot's C++
# lives in core/, ml-for-trading's code in numbered notebook dirs). ONE
# `git/trees?recursive=1` call yields the full path list so candidates come
# from REAL nested paths. API backoff (60/hr unauth) + per-repo cache keep it
# cheap; on any failure we fall back to the top-level+guesses path.
import json as _json
import math as _math
import time as _time

_TREE_SOURCE_EXTS: tuple[str, ...] = _SOURCE_EXTS + (".h", ".hpp", ".hh", ".cxx", ".m", ".mm")
_VENDOR_MARKERS: tuple[str, ...] = (
    "node_modules/", "vendor/", "third_party/", "third-party/", "thirdparty/",
    "dist/", "build/", ".min.", "/generated/", "site-packages/", "__pycache__/",
    ".venv/", "/deps/", "/.git/", "bower_components/", "/target/", "/out/",
)
EPISODE_TREE_MAX_BYTES = 4_000_000
EPISODE_TREE_API_COOLDOWN_SEC = 300.0
_TREE_CACHE_MAX = 256
_TREE_CACHE: dict[tuple, list] = {}
_tree_api_cooldown_until = 0.0


def _reset_tree_state() -> None:
    """Clear the tree cache + API cooldown. For tests only."""
    global _tree_api_cooldown_until
    _TREE_CACHE.clear()
    _tree_api_cooldown_until = 0.0


def _is_vendored(path: str) -> bool:
    pl = "/" + (path or "").lower()
    return any(m in pl for m in _VENDOR_MARKERS)


def _is_tree_source(path: str) -> bool:
    return any((path or "").lower().endswith(x) for x in _TREE_SOURCE_EXTS)


# Doc files are roast material too (2026-06-01): on thin-README/rich-project
# repos (minerva) the README says nothing but CONTRIBUTING/ARCHITECTURE/ROADMAP/
# docs/*.md carry the AI-boilerplate, the claims the code won't deliver, the
# flatlined roadmap. We fetch a COUPLE through the same source_files path so the
# author can open + cite them exactly like code.
_DOC_EXTS: tuple[str, ...] = (".md", ".mdx", ".rst", ".adoc", ".txt")
# Named docs worth opening (stem, any/no extension), beyond the generic exts.
_DOC_NAMES: frozenset[str] = frozenset({
    "contributing", "architecture", "changelog", "roadmap", "design",
    "governance", "security", "code_of_conduct", "history", "vision",
    "philosophy", "decisions", "rfc", "spec", "development", "manifesto",
})


def _is_readme_family(base: str) -> bool:
    """True for any README-family filename: README, README_EN, README_ZH,
    README.zh, README-cn, etc. (the basename, lowercased). NOT readmebot.md."""
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return stem == "readme" or stem.startswith(("readme_", "readme-", "readme."))


# AI-assistant / agent CONFIG files — meta-instructions for coding tools, NOT
# the project's own docs or code. Opening one (e.g. CLAUDE.md, GEMINI.md) is dead
# air: the avatar lands on a boring config blob and its cues don't ground
# (verified live 2026-06-03: Open-LLM-VTuber's source-selector picked CLAUDE.md +
# .gemini/GEMINI.md, the host opened CLAUDE.md, "let's get under the hood", and
# did NOTHING on it — every cue dropped). The host may still MENTION such a file
# exists from the file_tree ("they wrote a CLAUDE.md but no install guide"), but
# we never CAPTURE/OPEN it as roast source. Matched on the basename stem.
_AGENT_CONFIG_STEMS: frozenset[str] = frozenset({
    "claude", "agents", "agent", "gemini", "copilot-instructions",
    "cursorrules", "windsurfrules", "continue", "aider", "cline",
    ".cursorrules", ".windsurfrules", ".aider", "ai_rules", "llms",
})


def _is_agent_config(path: str) -> bool:
    """True for an AI-assistant/agent config file (CLAUDE.md, GEMINI.md,
    AGENTS.md, .cursorrules, copilot-instructions.md, …) — meta-config, not the
    project's docs/code. Never captured or opened as roast source."""
    base = (path or "").lower().rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return base in _AGENT_CONFIG_STEMS or stem in _AGENT_CONFIG_STEMS


def _is_tree_doc(path: str) -> bool:
    """True for a documentation file worth roasting — a doc-extension file or a
    named doc — EXCLUDING every README-family file, licenses, and AI-agent config.

    The root README is captured as rendered `readme_text`; LOCALIZED/duplicate
    READMEs (README_EN.md, README_ZH.md, docs/README.md, …) were being selected
    as source docs and opened as raw `?plain=1` blobs — an ugly, redundant
    side-trip the host kept jumping to (2026-06-03). So NO README-family file is
    a roast doc, at any path. Docs under docs/ are still covered by the ext check."""
    pl = (path or "").lower()
    if not pl:
        return False
    base = pl.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    if _is_readme_family(base):
        return False  # root + localized READMEs: root is readme_text, rest are dup raw-blob noise
    if _is_agent_config(pl):
        return False  # CLAUDE.md / GEMINI.md / AGENTS.md etc. — meta-config, not docs
    if "/" not in pl and stem in ("license", "licence", "copying", "notice"):
        return False  # licenses aren't roast material
    return base.endswith(_DOC_EXTS) or stem in _DOC_NAMES


def _is_rendered_doc_path(path: str) -> bool:
    """GitHub renders these as formatted HTML (no line gutter) by default — the
    blob needs ?plain=1 to expose #L/#LC line anchors for pointing."""
    pl = (path or "").lower()
    return pl.endswith((".md", ".mdx", ".rst", ".adoc"))


# JUNK the picker must never pick — NOT "the file a senior eng would open to
# judge the project": config files, generated type-defs/minified, fixtures and
# example/mock dirs, and the .lua/.json "config" files that snuck through last
# run (fff's empty_config.lua). Lockfiles aren't source extensions, so the ext
# filter already drops them.
_JUNK_DIR_MARKERS: tuple[str, ...] = (
    "/examples/", "/example/", "/fixtures/", "/fixture/", "/testdata/",
    "/mocks/", "/__mocks__/", "/__fixtures__/", "/sample/", "/samples/",
    # Docs/tutorial/benchmark dirs hold real-extension files that AREN'T the
    # project's code (fastapi picked docs_src/.../main.py over the fastapi/
    # package). Exclude them as candidates.
    "/docs/", "/docs_src/", "/doc/", "/demo/", "/demos/",
    "/tutorial/", "/tutorials/", "/benchmark/", "/benchmarks/", "/bench/",
)
# Implementation directories a reviewer opens first (path-centrality bonus).
_IMPL_DIR_MARKERS: tuple[str, ...] = (
    "/src/", "/lib/", "/crates/", "/pkg/", "/app/", "/internal/", "/core/",
    "/engine/", "/scene/", "/modules/", "/source/",
)


def _is_junk_path(path: str) -> bool:
    """True for files that aren't real implementation: config, generated,
    minified, type-defs, and fixture/example/mock dirs."""
    pl = "/" + (path or "").lower()
    base = pl.rsplit("/", 1)[-1]
    if any(m in pl for m in _JUNK_DIR_MARKERS):
        return True
    if base.endswith((".min.js", ".min.css", ".d.ts", ".pb.go", ".g.dart", "_pb2.py")):
        return True
    if ".config." in base:  # webpack.config.js, vite.config.ts, jest.config.js …
        return True
    # config-named files in config-ish formats (empty_config.lua, config.lua,
    # *_config.json). Keep real .py modules even if named *config.py (those are
    # often substantive); only the lua/json/toml/yaml config forms are junk.
    if "config" in base and base.endswith((".lua", ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg")):
        return True
    if base.startswith(("conf.", "settings.")) and base.endswith((".lua", ".json", ".yaml", ".yml")):
        return True
    return False


_IMPL_DIR_BASENAMES: frozenset[str] = frozenset({
    "src", "lib", "crates", "pkg", "app", "internal", "core", "engine",
    "scene", "source", "modules",
})


def _top_segment(path: str) -> str:
    """The first path segment (the top-level dir), or '<root>' for a root file."""
    p = (path or "")
    return p.split("/", 1)[0] if "/" in p else "<root>"


def _repo_name_aliases(repo_name: str) -> set[str]:
    n = (repo_name or "").lower()
    return {n, n.replace("-", "_"), n.replace("-", "")} - {""}


def _is_test_path(path: str) -> bool:
    pl = "/" + (path or "").lower()
    return "test" in pl or "spec" in pl


def _main_package_segment(src_paths, repo_name: str) -> "str | None":
    """The top-level dir that holds the project's CODE, found by SOURCE DENSITY
    (not hardcoded names): the segment with the most NON-TEST source files is
    almost always the real package. So `fastapi/` beats `docs_src/`+`tests/`,
    and gin's root `.go` files beat `internal/`. Ties break toward a segment
    matching the repo name, then a conventional impl dir."""
    from collections import Counter
    impl = [p for p in src_paths if not _is_test_path(p)] or list(src_paths)
    counts = Counter(_top_segment(p) for p in impl)
    if not counts:
        return None
    aliases = _repo_name_aliases(repo_name)
    return max(
        counts,
        key=lambda seg: (
            counts[seg],                       # 1. most source files = the package
            seg.lower() in aliases,            # 2. matches the repo name
            seg.lower() in _IMPL_DIR_BASENAMES,  # 3. a conventional impl dir
        ),
    )


def _score_source_path(path: str, size: int, *, main_pkg: "str | None" = None, repo_name: str = "") -> float:
    """Rank a candidate by how central it is to the PROJECT — "the file a senior
    eng opens to judge it". The dominant signal is membership in the
    density-detected main package (`main_pkg`); then size/centrality; a
    repo-name-dir bonus; a TEMPERED entry-point bonus (never inside test dirs,
    and only in the package/root so a docs/tests `main.py` can't outrank the
    real core); minus a test penalty."""
    pl = "/" + (path or "").lower()
    base = pl.rsplit("/", 1)[-1]
    seg = _top_segment(path)
    is_test = _is_test_path(path)
    score = _math.log10(max(int(size or 0), 1))            # 0..~6 by size
    if main_pkg is not None and seg == main_pkg:
        score += 4.0                                       # the real package (density)
    elif any(d in pl for d in _IMPL_DIR_MARKERS):
        score += 3.0                                       # impl-dir heuristic fallback
    if seg.lower() in _repo_name_aliases(repo_name):
        score += 1.0                                       # dir named after the repo
    if (
        base in {e.lower() for e in _ENTRY_POINT_NAMES}
        and not is_test
        and (main_pkg is None or seg == main_pkg or seg == "<root>")
    ):
        score += 2.0                                       # tempered entry-point
    if is_test:
        score -= 2.5
    return score


def _pick_candidates_from_tree(paths_sizes, *, repo_name: str = "", max_candidates: int = 6) -> list[str]:
    """Pick the most reviewable source paths from the FULL recursive tree (real
    nested paths). Excludes vendored + junk (config/fixtures/docs/examples),
    detects the project's real package by source density, and ranks
    package/core implementation files above docs/tests/utility code. Returns
    the top `max_candidates`, implementation-first."""
    src = [
        (p, s) for p, s in paths_sizes
        if _is_tree_source(p) and not _is_vendored(p) and not _is_junk_path(p)
    ]
    if not src:
        return []
    main_pkg = _main_package_segment([p for p, _s in src], repo_name)
    src.sort(
        key=lambda ps: (
            _score_source_path(ps[0], ps[1], main_pkg=main_pkg, repo_name=repo_name),
            -ps[0].count("/"),
        ),
        reverse=True,
    )
    return [p for p, _s in src[:max_candidates]]


_SELECT_FILES_SYSTEM = (
    "You pick source files for a live code review of a GitHub repo. Given a list "
    "of file paths, return ONLY the 2-3 files a senior engineer opens to judge "
    "THIS project — the CORE implementation that the rest of the repo depends on. "
    "Exclude peripheral packages, configs, lockfiles, examples/demos, tests, "
    "generated or minified code, and type stubs. Reply with ONLY a JSON array of "
    "exact paths copied verbatim from the list — no prose, no markdown fences."
)
_SELECT_DIR_SYSTEM = (
    "You pick the ONE directory holding a repo's CORE implementation — the "
    "package the rest depends on, not examples, configs, docs, tests, or "
    "peripheral packages. Reply with ONLY that directory path, copied verbatim."
)
_SELECT_DOCS_SYSTEM = (
    "You pick DOCUMENTATION files worth roasting on a live code-review show. From "
    "the list, return ONLY the 0-2 docs that would be FUNNY or DAMNING to open: "
    "AI-generated boilerplate, grand claims the code can't deliver, a roadmap of "
    "unchecked boxes, a CONTRIBUTING/ARCHITECTURE doc that over-promises or "
    "contradicts the actual project. Skip docs that are fine, short, or boring. "
    "Reply with ONLY a JSON array of exact paths copied verbatim — an empty array "
    "[] when none are worth it. No prose, no markdown fences."
)
# Doc-candidate budget for the LLM prompt (bounded so the ask stays cheap).
EPISODE_DOC_SELECT_MAX_PATHS = 40


def _pick_doc_candidates_from_tree(tree, *, max_candidates: int = EPISODE_DOC_SELECT_MAX_PATHS) -> list[str]:
    """Doc paths worth offering the selector, shallowest-first (top-level
    CONTRIBUTING/ARCHITECTURE/ROADMAP before deep docs/), vendored excluded."""
    docs = [
        p for p, _s in tree
        if _is_tree_doc(p) and not _is_vendored(p)
    ]
    docs.sort(key=lambda p: (p.count("/"), len(p)))
    return docs[:max_candidates]


def _llm_area(path: str) -> str:
    """The package/area a path belongs to: its first up-to-2 segments. Groups
    `packages/core/src/x.ts` and `packages/core/src/y.ts` under `packages/core`
    so a monorepo collapses to selectable package units."""
    segs = path.split("/")
    if len(segs) > 2:
        return "/".join(segs[:2])
    return segs[0] if len(segs) > 1 else "<root>"


def _parse_path_array(raw: str) -> list[str]:
    """Extract a JSON string array from an LLM reply (tolerant of fences/prose)."""
    if not raw:
        return []
    s = raw.strip()
    if "[" in s and "]" in s:
        s = s[s.find("["): s.rfind("]") + 1]
    try:
        data = _json.loads(s)
    except Exception:  # noqa: BLE001
        return []
    return [str(x) for x in data if isinstance(x, str)] if isinstance(data, list) else []


async def select_source_paths_via_llm(
    tree, repo_name: str, *, complete, max_files: int = EPISODE_MAX_SOURCE_FILES,
    max_docs: int = EPISODE_MAX_DOC_FILES,
) -> "list[str] | None":
    """Let the LLM pick the core source files from the FULL recursive tree.

    `tree` is [(path, size)] from `_fetch_repo_tree`. `complete(system, user) ->
    str` is an injected async LLM call. Filters to real source first (drops
    tests/configs/generated/docs/fixtures/vendored — reusing the same predicates
    as the heuristic), then:
      - normal repos (≤ EPISODE_LLM_SELECT_MAX_PATHS source files): send all
        paths, ask for 2-3 core files;
      - huge repos (monorepos): collapse to package/area dirs with file counts,
        ask which dir holds the core, then list that dir's source paths and ask
        for 2-3 files.
    Returns validated paths (verbatim from the tree) or None on any failure —
    the caller then uses `_pick_candidates_from_tree`. Never raises."""
    try:
        src = [
            p for p, _s in tree
            if _is_tree_source(p)
            and not _is_vendored(p)
            and not _is_junk_path(p)
            and not _is_test_path(p)  # tests aren't core; the heuristic only penalizes, we drop
        ]
        if not src:
            return None
        src_set = set(src)
        paths_for_pick = src
        if len(src) > EPISODE_LLM_SELECT_MAX_PATHS:
            from collections import Counter
            counts = Counter(_llm_area(p) for p in src)
            top = [a for a, _c in counts.most_common(EPISODE_LLM_SELECT_MAX_DIRS)]
            dir_list = "\n".join(f"{a}/  ({counts[a]} source files)" for a in top)
            chosen_raw = await complete(
                _SELECT_DIR_SYSTEM,
                f"Repo: {repo_name}\nDirectories (path — source-file count):\n{dir_list}",
            )
            chosen_dir = None
            c = (chosen_raw or "").strip().strip('"').rstrip("/").lstrip("/")
            for a in top:
                al = a.rstrip("/").lower()
                if al == c.lower() or (c and c.lower().endswith(al)):
                    chosen_dir = a
                    break
            chosen_dir = chosen_dir or top[0]
            sub = sorted((p for p in src if _llm_area(p) == chosen_dir), key=lambda p: p.count("/"))
            paths_for_pick = sub[:EPISODE_LLM_SELECT_MAX_PATHS]
        raw = await complete(
            _SELECT_FILES_SYSTEM,
            f"Repo: {repo_name}\nFiles:\n" + "\n".join(paths_for_pick),
        )
        out: list[str] = []
        for p in _parse_path_array(raw):
            p = p.strip().strip('"').lstrip("/")
            if p in src_set:
                pick = p
            else:
                matches = [s for s in src_set if s == p or s.endswith("/" + p)]
                pick = matches[0] if len(matches) == 1 else None
            if pick and pick not in out:
                out.append(pick)
            if len(out) >= max_files:
                break
        # Docs as roast material (2026-06-01): offer the LLM a couple doc files
        # to open ALONGSIDE the code (the README is often the weakest doc on a
        # rich project). Best-effort and bounded; a failure here never drops the
        # code picks. Returned after the code paths so fetch keeps code priority.
        if max_docs > 0:
            try:
                doc_cands = _pick_doc_candidates_from_tree(tree)
                if doc_cands:
                    doc_set = set(doc_cands)
                    raw_docs = await complete(
                        _SELECT_DOCS_SYSTEM,
                        f"Repo: {repo_name}\nDocs:\n" + "\n".join(doc_cands),
                    )
                    picked_docs = 0
                    for p in _parse_path_array(raw_docs):
                        p = p.strip().strip('"').lstrip("/")
                        if p in doc_set:
                            pick = p
                        else:
                            m = [s for s in doc_set if s == p or s.endswith("/" + p)]
                            pick = m[0] if len(m) == 1 else None
                        if pick and pick not in out:
                            out.append(pick)
                            picked_docs += 1
                        if picked_docs >= max_docs:
                            break
            except Exception:  # noqa: BLE001 — doc selection is a bonus, never fatal
                pass
        return out or None
    except Exception:  # noqa: BLE001 — selection is best-effort; fall back to heuristic
        return None


async def _fetch_repo_tree(owner: str, name: str, branch: str, fetch) -> "list | None":
    """The repo's full blob path list via one git/trees?recursive=1 call, as
    [(path, size)]. Per-repo cached; backs off `EPISODE_TREE_API_COOLDOWN_SEC`
    on any failure (rate limit / network). Returns None when unavailable —
    caller falls back to the top-level+guesses candidates."""
    global _tree_api_cooldown_until
    key = (owner, name, branch)
    if key in _TREE_CACHE:
        return _TREE_CACHE[key]
    now = _time.monotonic()
    if now < _tree_api_cooldown_until:
        return None
    url = f"https://api.github.com/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
    try:
        text = await fetch(url, EPISODE_SOURCE_FETCH_TIMEOUT_SEC * 2, EPISODE_TREE_MAX_BYTES)
    except Exception:  # noqa: BLE001
        text = None
    if not text:
        _tree_api_cooldown_until = now + EPISODE_TREE_API_COOLDOWN_SEC
        logger.info(
            "episode.tree_api_unavailable owner=%s name=%s cooldown_sec=%s",
            owner, name, EPISODE_TREE_API_COOLDOWN_SEC,
        )
        return None
    try:
        data = _json.loads(text)
        out = [
            (e["path"], int(e.get("size", 0) or 0))
            for e in data.get("tree", [])
            if e.get("type") == "blob" and e.get("path")
        ]
    except Exception:  # noqa: BLE001 — malformed/truncated JSON → fall back
        return None
    if len(_TREE_CACHE) >= _TREE_CACHE_MAX:
        _TREE_CACHE.clear()
    _TREE_CACHE[key] = out
    return out


async def _resolve_source_branch(owner: str, name: str, probe_path: str, fetch) -> str | None:
    """Resolve the repo's default branch by probing a known-existing path on
    main then master (the two GitHub defaults). Returns the branch or None."""
    for branch in ("main", "master"):
        try:
            text = await fetch(
                f"https://raw.githubusercontent.com/{owner}/{name}/{branch}/{probe_path}",
                EPISODE_SOURCE_FETCH_TIMEOUT_SEC, EPISODE_SOURCE_MAX_BYTES,
            )
        except Exception:  # noqa: BLE001 — branch probe is best-effort
            return None
        if text is not None:
            return branch
    return None


async def _fetch_one_source(owner, name, branch, path, fetch) -> "SourceFile | None":
    raw_url = f"https://raw.githubusercontent.com/{owner}/{name}/{branch}/{path}"
    text = await fetch(raw_url, EPISODE_SOURCE_FETCH_TIMEOUT_SEC, EPISODE_SOURCE_MAX_BYTES)
    if not text or not text.strip():
        return None
    blob_url = f"https://github.com/{owner}/{name}/blob/{branch}/{path}"
    # A rendered doc (.md/.rst/…) shows formatted HTML with no line gutter, so
    # #L/#LC point cues wouldn't resolve. ?plain=1 forces the line-numbered
    # source view — the cursor can then land on a cited line (2026-06-01).
    if _is_rendered_doc_path(path):
        blob_url += "?plain=1"
    return SourceFile(path=path, text=text, blob_url=blob_url, lines=text.count("\n") + 1)


async def fetch_source_files(
    owner: str,
    name: str,
    file_tree,
    *,
    fetch=None,
    max_files: int = EPISODE_MAX_SOURCE_FILES,
    max_docs: int = EPISODE_MAX_DOC_FILES,
    select=None,
) -> tuple[SourceFile, ...]:
    """Fetch source for up to `max_files` key files via raw.githubusercontent.com.

    `fetch(url, timeout_sec, max_bytes) -> str | None` is injectable so tests
    run without network. Resolves the branch once (main→master), then fetches
    top-level candidates + a few speculative nested entry points concurrently,
    keeping the first `max_files` that return content (candidate priority
    order). Never raises — returns () on any failure."""
    def _log(files, branch, reason, *, candidates=(), tree_blobs=None, source="") -> None:
        # ALWAYS emit episode.source_fetched (even files=0) WITH a reason, so
        # degradation-to-README is visible in the logs, never silent.
        logger.info(
            "episode.source_fetched owner=%s name=%s branch=%s files=%s reason=%s source=%s "
            "tree_blobs=%s candidates=%s paths=%s",
            owner, name, branch, len(files), reason, source,
            tree_blobs, list(candidates)[:8], [s.path for s in files],
        )

    if not owner or not name:
        _log((), None, "missing_owner_or_name")
        return ()
    fetch = fetch or _raw_get
    top = _pick_source_candidates(file_tree)
    # Probe the branch with a path we KNOW exists (a top-level file) when we
    # have one; else README.md (present on essentially every repo we roast).
    probe = top[0] if top else "README.md"
    branch = await _resolve_source_branch(owner, name, probe, fetch)
    if branch is None:
        _log((), None, "branch_unresolved")
        return ()
    # Prefer REAL nested paths from the recursive tree (issue 1) — covers
    # monorepo/nested/notebook layouts the top-level tree can't see. Fall back
    # to the top-level picks + speculative src/ guesses when the API is
    # unavailable (rate-limited / cooldown / network).
    tree = await _fetch_repo_tree(owner, name, branch, fetch)
    if tree:
        # Prefer the LLM's pick from the filtered tree (it can tell core from
        # peripheral; the scorer can't — remotion regressed to google-fonts).
        # Time-boxed; falls back to the density/path heuristic on miss/timeout.
        candidates = None
        if select is not None:
            try:
                picked = await asyncio.wait_for(
                    select_source_paths_via_llm(
                        tree, name, complete=select, max_files=max_files, max_docs=max_docs,
                    ),
                    timeout=EPISODE_LLM_SELECT_TIMEOUT_SEC,
                )
            except Exception:  # noqa: BLE001 — timeout/transport → heuristic
                picked = None
            if picked:
                candidates = picked
                cand_source = "llm_selected"
        if candidates is None:
            candidates = _pick_candidates_from_tree(tree, repo_name=name)
            cand_source = "recursive_tree"
        tree_blobs = len(tree)
    else:
        candidates = list(dict.fromkeys([*top, *_NESTED_ENTRY_GUESSES]))
        cand_source = "top_level_fallback"
        tree_blobs = None
    if not candidates:
        _log((), branch, "no_candidates", tree_blobs=tree_blobs, source=cand_source)
        return ()
    results = await asyncio.gather(
        *[_fetch_one_source(owner, name, branch, p, fetch) for p in candidates],
        return_exceptions=True,
    )
    # The LLM selector already bounded its picks to code (≤max_files) + docs
    # (≤max_docs), code first — keep them all so docs aren't evicted by the
    # code cap. The heuristic/fallback path (unbounded-ish) stays capped at
    # max_files (code only) as before.
    fetch_cap = (max_files + max_docs) if cand_source == "llm_selected" else max_files
    out: list[SourceFile] = []
    for r in results:  # gather preserves candidate (priority) order
        if isinstance(r, SourceFile):
            out.append(r)
            if len(out) >= fetch_cap:
                break
    _log(
        out, branch, "ok" if out else "all_fetches_failed",
        candidates=candidates, tree_blobs=tree_blobs, source=cand_source,
    )
    return tuple(out)


async def capture_repo(
    executor,
    url: str,
    *,
    limits: ScoutLimits | None = None,
    select=None,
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
    # §7+§8 Task 5: pre-fetch curiosity-matched links (homepage/demo/playground/...)
    homepage_url = snapshot.repo_map.homepage_url if snapshot.repo_map else None
    outline = await _attach_peeks(outline, homepage_url=homepage_url)
    # 2026-06-01: fetch a few key files' SOURCE so the host reviews actual code,
    # not just the README. raw.githubusercontent.com (CDN, not API-rate-limited),
    # concurrent + timed, behind compile-ahead. Best-effort — failures leave
    # source_files empty and the episode degrades to README-only review.
    source_files: tuple[SourceFile, ...] = ()
    rm = snapshot.repo_map
    if rm is not None:
        try:
            source_files = await fetch_source_files(rm.owner, rm.name, rm.file_tree, select=select)
        except Exception as e:  # noqa: BLE001 — never let source capture break the episode
            logger.warning("episode.source_fetch_failed url=%s error=%s", url, str(e)[:160])
            source_files = ()
        if not source_files:
            # Greppable so the soak shows the code-review-vs-README-only rate.
            logger.warning("episode.source_degraded_to_readme url=%s — reviewing README only", url)
    bundle = EvidenceBundle(
        repo_url=url,
        snapshot=snapshot,
        readme_text=readme_text,
        outline=outline,
        source_files=source_files,
    )
    logger.info(
        "episode.capture url=%s is_repo=%s readme_chars=%s outline_entries=%s "
        "images=%s videos=%s anchors=%s elements=%s peeks=%s source_files=%s",
        url,
        bundle.is_repo,
        len(readme_text),
        len(outline),
        sum(1 for e in outline if e.kind == "image"),
        sum(1 for e in outline if e.kind == "video"),
        len(bundle.anchors),
        len(bundle.viewport_elements),
        sum(1 for e in outline if e.peek is not None),
        len(source_files),
    )
    return bundle
