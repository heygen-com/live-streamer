# Episode Transition & Autonomous Discovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the cross-episode loop — when one episode finishes, the next one (chat or autonomous) compiles ahead of the buffer drain, transitions with avatar-visible navigation theater, and never re-roasts a repo already in `ShowLedger.recent()` without an explicit chat callback.

**Architecture:** Three subsystems on the existing episode v2 pipeline. (1) A pusher-side compile-ahead trigger + an eager hidden trending preflight so N+1 is queued during N's audio. (2) Four mini-episode transition authors (DIRECT_ACK, GOOGLE_ACK, TRENDING_BROWSE, CALLBACK-as-modifier) each a one-shot LLM call inheriting `SHOW_VOICE`. (3) Link curiosity via httpx pre-fetch + a new `visit_link` cue intent the grounder deterministically maps to click+wait+back. All four are gated by the existing chat-queue → seed → trending fallback chain.

**Tech Stack:** Python 3.11 async, anthropic SDK (existing streaming `SceneTextClient`), Playwright (existing hidden + visible executors), httpx (existing dep), respx (NEW test dep), pytest-asyncio.

**Reporting policy (verbatim from operator standing rules):** NO `git add`, NO `git commit`, including from subagents. Each task ends with a REPORT step that lists: changed files, tests run + counts, any uncertainty. The operator owns commits.

**Spec:** [docs/superpowers/specs/2026-05-28-episode-transition-and-discovery-design.md](../specs/2026-05-28-episode-transition-and-discovery-design.md)

**Baseline:** `cd showrunner && uv run pytest -q` → 687 passing as of 2026-05-28. Default suite must stay green between tasks. Live suite (`uv run pytest -m live -q`) is opt-in; skipped by default; Anthropic tests gated on `ANTHROPIC_API_KEY`.

---

## Type contracts (single source of truth — referenced by tasks)

These names and signatures MUST match exactly across all tasks. Drift = bug.

```python
# showrunner/showrunner/trending_map.py  (Task 1)
@dataclass(frozen=True)
class TrendingEntry:
    repo_slug: str          # "owner/name"
    repo_url: str           # "https://github.com/owner/name"
    headline_text: str
    description: str
    selector: str           # css=a[href$="/owner/name"]
    rank: int               # 1..N (1-based position on the page)
    language: str | None

@dataclass(frozen=True)
class TrendingMap:
    entries: tuple[TrendingEntry, ...]
    period: str             # "today" | "weekly" | "monthly"

    def filter_against(self, ledger_slugs: frozenset[str]) -> "TrendingMap": ...
    def filter_low_signal(self) -> "TrendingMap": ...

# showrunner/showrunner/link_peek.py  (Task 4)
@dataclass(frozen=True)
class LinkPeek:
    title: str
    summary: str            # ≤400 chars, cleaned
    final_url: str          # after redirects

async def peek_link(
    url: str,
    *,
    timeout_sec: float = 1.0,
    max_bytes: int = 30_000,
) -> LinkPeek | None: ...

# showrunner/showrunner/episode_transitions.py  (Task 8)
class TransitionKind(str, Enum):
    DIRECT_ACK = "direct_ack"
    GOOGLE_ACK = "google_ack"
    CALLBACK = "callback"
    TRENDING_BROWSE = "trending_browse"

@dataclass(frozen=True)
class TransitionContext:
    kind: TransitionKind
    submitter: str | None
    target_repo_slug: str | None
    target_repo_url: str | None
    prior_summary: EpisodeSummary | None           # CALLBACK only
    collapsed_submitters: tuple[str, ...]          # CALLBACK only, ≤3 entries
    trending_map: TrendingMap | None               # TRENDING_BROWSE only
    memory: str

async def author_transition(client, ctx: TransitionContext) -> tuple[Scene, ...]: ...

# showrunner/showrunner/show_ledger.py  (Task 1 sub-edit)
class ShowLedger:
    def recent_slugs(self, n: int | None = None) -> frozenset[str]: ...   # NEW

# showrunner/showrunner/episode_capture.py  (Task 3 / Task 5)
@dataclass(frozen=True)
class TrendingBundle:
    trending_url: str
    snapshot: PageSnapshot
    map: TrendingMap

async def capture_trending(executor) -> TrendingBundle: ...

CURIOSITY_KEYWORDS: frozenset[str] = frozenset({
    "homepage", "demo", "playground", "try", "live", "site", "preview"
})

# OutlineEntry gains:
peek: LinkPeek | None = None

# showrunner/showrunner/episode_author.py  (Task 6)
CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section", "visit_link"})  # extended

@dataclass(frozen=True)
class CueIntent:
    kind: str
    text: str
    anchor: str = ""
    visit_link_url: str = ""    # NEW — populated for kind="visit_link"

# showrunner/showrunner/episode_pipeline.py  (Task 9)
async def produce_trending_pick(
    executor, client, memory: str,
) -> tuple[TrendingEntry, Scene] | None: ...

# showrunner/showrunner/autonomous_loop.py  (Task 10+)
@dataclass(frozen=True)
class _EpisodeSource:
    transition: TransitionKind                        # NEW — always set
    url: str                                          # may be "" for TRENDING_BROWSE pre-pick
    submitter: str | None
    chat_request_id: int | None
    nav_scene: ScenePlannerResult | None              # legacy
    transition_scenes: tuple[Scene, ...] = ()         # NEW
    prior_summary: EpisodeSummary | None = None       # NEW (CALLBACK prefix only)
    collapsed_chat_request_ids: tuple[int, ...] = ()  # NEW
    bad_url: bool = False
```

---

## File structure

**New files (created by tasks below):**

| Path | Owner of | Created in |
|---|---|---|
| `showrunner/showrunner/trending_map.py` | `TrendingEntry`, `TrendingMap` + filters | Task 1 |
| `showrunner/showrunner/link_peek.py` | `LinkPeek`, `peek_link()` | Task 4 |
| `showrunner/showrunner/episode_transitions.py` | `TransitionKind`, `TransitionContext`, `author_transition()` | Task 8 |
| `showrunner/tests/test_trending_map.py` | trending_map unit tests | Task 1 |
| `showrunner/tests/test_browser_scout_trending.py` | `_safe_trending_map` unit tests | Task 2 |
| `showrunner/tests/test_episode_capture_trending.py` | `capture_trending` + link peek attach | Tasks 3, 5 |
| `showrunner/tests/test_link_peek.py` | `peek_link` unit tests (respx) | Task 4 |
| `showrunner/tests/test_episode_grounder_visit_link.py` | `visit_link` → click+back | Task 7 |
| `showrunner/tests/test_episode_transitions.py` | 4-kind transition author tests | Task 8 |
| `showrunner/tests/test_episode_pipeline_trending_pick.py` | `produce_trending_pick` | Task 9 |
| `showrunner/tests/test_callback_collapse.py` | source-selector Phase A/B | Task 11 |
| `showrunner/tests/live/__init__.py` | namespace | Task 16 |
| `showrunner/tests/live/test_trending_parse_live.py` | live Playwright trending | Task 16 |
| `showrunner/tests/live/test_anthropic_transitions_live.py` | live Anthropic calls | Task 16 |
| `showrunner/tests/live/test_peek_link_live.py` | live httpx peeks | Task 16 |
| `showrunner/MANUAL_SMOKE_TRANSITIONS.md` | manual e2e checklist | Task 17 |

**Modified files:**

| Path | What changes | Tasks touching it |
|---|---|---|
| `showrunner/showrunner/show_ledger.py` | Add `recent_slugs()` helper | Task 1 |
| `showrunner/showrunner/browser_scout.py` | Add `_safe_trending_map`, extend `snapshot_page` | Task 2 |
| `showrunner/showrunner/browser_director.py` | Add `PageSnapshot.trending_map` field | Task 2 |
| `showrunner/showrunner/episode_capture.py` | Add `capture_trending`, attach `peek` to outline entries | Tasks 3, 5 |
| `showrunner/showrunner/episode_author.py` | Extend `CUE_INTENT_KINDS`; extend `CueIntent`; preserve `visit_link_url` in `_parse_cue_intent`; pass `peek` in payload | Tasks 5, 6 |
| `showrunner/showrunner/episode_grounder.py` | Map `visit_link` → click+wait+back; reject mailto/javascript | Task 7 |
| `showrunner/showrunner/episode_pipeline.py` | Add `produce_trending_pick` | Task 9 |
| `showrunner/showrunner/autonomous_loop.py` | `_EpisodeSource` evolution, Phase A/B selector, preflight, compile-ahead trigger, dispatch | Tasks 10-14 |
| `showrunner/tools/run_autonomous_loop.py` | New flags + env + producer wiring | Task 15 |
| `showrunner/pyproject.toml` | Add `respx` to dev deps | Task 4 |
| `showrunner/pytest.ini` (or `pyproject.toml`) | Register `live` marker | Task 16 |

**Unchanged contracts (do NOT modify):**
- `showrunner/showrunner/safe_fallback.py`
- `showrunner/showrunner/buffer_policy.py`
- `showrunner/showrunner/runtime.py`
- `showrunner/showrunner/commit_queue.py`
- `showrunner/showrunner/cues.py` (no new cue ops — `visit_link` reuses `click` + `wander` + `back` + `new_tab` + `close_tab`)
- Reactive path of `_plan_one_scene` (episode mode default OFF; the new code only runs when `episode_mode=True`)

---

## TDD pattern for every task

Each implementation task follows this 5-step shape. Replace any "Commit" you've seen in other plans with "Report" — this project's operator owns commits.

1. **Write the failing test(s)** — full code, no placeholders
2. **Run to confirm failure** — `cd showrunner && uv run pytest -q tests/path/test.py` → expect a non-zero exit with a clear error (e.g. `ImportError` or `AttributeError` for the new symbol)
3. **Write the minimal implementation** — full code, no placeholders
4. **Run to confirm pass + no regressions** — `cd showrunner && uv run pytest -q tests/path/test.py` then `cd showrunner && uv run pytest -q` → expect "X passed" with no new failures
5. **Report** — print to operator: changed files, test counts (new + total), any uncertainty. NO `git add`, NO `git commit`.

---

## Task 1: trending_map module + ShowLedger.recent_slugs()

**Files:**
- Create: `showrunner/showrunner/trending_map.py`
- Create: `showrunner/tests/test_trending_map.py`
- Modify: `showrunner/showrunner/show_ledger.py` (add `recent_slugs` method)

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_trending_map.py` with:

```python
"""Plan §7+§8 Task 1: TrendingEntry/TrendingMap contract and filters."""

from showrunner.show_ledger import EpisodeSummary, ShowLedger
from showrunner.trending_map import TrendingEntry, TrendingMap


def _entry(rank: int, slug: str, *, language: str | None = "Python", description: str = "x") -> TrendingEntry:
    return TrendingEntry(
        repo_slug=slug,
        repo_url=f"https://github.com/{slug}",
        headline_text=slug,
        description=description,
        selector=f'css=a[href$="/{slug}"]',
        rank=rank,
        language=language,
    )


def test_filter_against_drops_only_overlapping_slugs() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two"), _entry(3, "c/three")), period="today")
    filtered = tm.filter_against(frozenset({"b/two"}))
    assert [e.repo_slug for e in filtered.entries] == ["a/one", "c/three"]
    assert filtered.period == "today"


def test_filter_against_full_overlap_returns_empty_entries() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")
    filtered = tm.filter_against(frozenset({"a/one", "b/two"}))
    assert filtered.entries == ()


def test_filter_against_no_overlap_returns_same() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"),), period="today")
    filtered = tm.filter_against(frozenset({"x/none"}))
    assert filtered.entries == tm.entries


def test_filter_low_signal_drops_language_none_and_empty_description() -> None:
    tm = TrendingMap(
        entries=(
            _entry(1, "a/keep", language="Python", description="real description"),
            _entry(2, "b/no-lang", language=None, description="ok"),
            _entry(3, "c/empty-desc", language="Rust", description=""),
            _entry(4, "d/whitespace-desc", language="Go", description="   "),
        ),
        period="today",
    )
    filtered = tm.filter_low_signal()
    assert [e.repo_slug for e in filtered.entries] == ["a/keep"]


def test_filter_chain_preserves_period() -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="weekly")
    chained = tm.filter_against(frozenset({"b/two"})).filter_low_signal()
    assert chained.period == "weekly"
    assert chained.entries == (_entry(1, "a/one"),)


def test_show_ledger_recent_slugs_empty() -> None:
    assert ShowLedger().recent_slugs() == frozenset()


def test_show_ledger_recent_slugs_defaults_to_max_history() -> None:
    ledger = ShowLedger(max_history=3)
    for i in range(5):
        ledger.record(EpisodeSummary(repo=f"r/{i}", score=i * 10, verdict_line="x"))
    # max_history=3 so only r/4, r/3, r/2 remain — default n=None means full window.
    assert ledger.recent_slugs() == frozenset({"r/4", "r/3", "r/2"})


def test_show_ledger_recent_slugs_caps_n() -> None:
    ledger = ShowLedger(max_history=6)
    for i in range(5):
        ledger.record(EpisodeSummary(repo=f"r/{i}", score=i, verdict_line="x"))
    assert ledger.recent_slugs(n=2) == frozenset({"r/4", "r/3"})
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_trending_map.py
```

Expected: ImportError on `showrunner.trending_map` (module doesn't exist yet).

- [ ] **Step 3: Implement trending_map**

Create `showrunner/showrunner/trending_map.py`:

```python
"""TrendingMap: structured view of github.com/trending for autonomous discovery.

Mirrors `RepoMap.anchors` in shape so the LLM can pick a repo card the same
way it picks a README anchor. `filter_against` drops entries whose
`repo_slug` is in the cross-episode ledger (no re-roasting). `filter_low_signal`
drops entries that look like trending spam — no language tag, no description.
Both filters return NEW TrendingMaps; the original is immutable (frozen).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TrendingEntry:
    """One repo card on github.com/trending."""

    repo_slug: str          # "owner/name" — the anti-dup key vs ShowLedger
    repo_url: str           # absolute https URL the click lands on
    headline_text: str      # visible card text (used as the LLM's "ref text")
    description: str        # short repo description from the card
    selector: str           # css=a[href$="/owner/name"] — Playwright-stable
    rank: int               # 1..N — position on the page
    language: str | None    # "Python", etc. (None when GitHub omits it)


@dataclass(frozen=True)
class TrendingMap:
    """Bounded list of trending entries + the trending period."""

    entries: tuple[TrendingEntry, ...]
    period: str             # "today" | "weekly" | "monthly"

    def filter_against(self, ledger_slugs: frozenset[str]) -> "TrendingMap":
        """Drop entries whose repo_slug is in `ledger_slugs`."""
        if not ledger_slugs:
            return self
        kept = tuple(e for e in self.entries if e.repo_slug not in ledger_slugs)
        return TrendingMap(entries=kept, period=self.period)

    def filter_low_signal(self) -> "TrendingMap":
        """Drop entries with no language OR no non-whitespace description."""
        kept = tuple(
            e for e in self.entries
            if e.language is not None and (e.description or "").strip()
        )
        return TrendingMap(entries=kept, period=self.period)
```

Add `recent_slugs` to `showrunner/showrunner/show_ledger.py` (insert after the existing `render` method, before the closing of the class):

```python
    def recent_slugs(self, n: int | None = None) -> frozenset[str]:
        """The `repo` field of the `n` most-recent summaries as a frozenset.

        Convenience for trending-map filtering — callers want a set, not a
        list. `n=None` returns the full bounded window (max_history).
        """
        cap = self.max_history if n is None else max(0, int(n))
        return frozenset(s.repo for s in list(self._history)[:cap])
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_trending_map.py
cd showrunner && uv run pytest -q
```

Expected: `tests/test_trending_map.py` 8 passed; full suite 695 passed (687 baseline + 8 new).

- [ ] **Step 5: Report**

Report to operator: created `showrunner/showrunner/trending_map.py`, `showrunner/tests/test_trending_map.py`; modified `showrunner/showrunner/show_ledger.py` (added `recent_slugs`). Tests: +8 new, full suite green. NO commit.

---

## Task 2: browser_scout._safe_trending_map + PageSnapshot.trending_map

**Files:**
- Modify: `showrunner/showrunner/browser_director.py` (`PageSnapshot` dataclass — add `trending_map` field)
- Modify: `showrunner/showrunner/browser_scout.py` (`_safe_trending_map` + `snapshot_page` integration)
- Create: `showrunner/tests/test_browser_scout_trending.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_browser_scout_trending.py`:

```python
"""Plan §7+§8 Task 2: _safe_trending_map parses github.com/trending DOM.

We mock playwright's `Page.evaluate` to return a fixture list shaped like
what the JS scraper produces. This keeps the test deterministic and fast;
the LIVE Playwright check lives in tests/live/test_trending_parse_live.py.
"""

import pytest

from showrunner.browser_scout import _safe_trending_map, ScoutLimits


class _FakePage:
    """Minimal page double matching the surface _safe_trending_map uses."""

    def __init__(self, url: str, evaluate_return):
        self._url = url
        self._evaluate_return = evaluate_return

    @property
    def url(self) -> str:
        return self._url

    async def evaluate(self, _script, *_args):
        return self._evaluate_return


_FIXTURE_ENTRIES = [
    {
        "repo_slug": "kuzu-db/kuzu",
        "repo_url": "https://github.com/kuzu-db/kuzu",
        "headline_text": "kuzu-db / kuzu",
        "description": "Embeddable property graph database",
        "rank": 1,
        "language": "C++",
    },
    {
        "repo_slug": "astral-sh/ruff",
        "repo_url": "https://github.com/astral-sh/ruff",
        "headline_text": "astral-sh / ruff",
        "description": "An extremely fast Python linter",
        "rank": 2,
        "language": "Rust",
    },
]


@pytest.mark.asyncio
async def test_safe_trending_map_returns_none_off_trending() -> None:
    page = _FakePage(url="https://github.com/owner/repo", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is None


@pytest.mark.asyncio
async def test_safe_trending_map_parses_today() -> None:
    page = _FakePage(url="https://github.com/trending", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.period == "today"
    assert [e.repo_slug for e in out.entries] == ["kuzu-db/kuzu", "astral-sh/ruff"]
    # Selector must be the stable href-ends-with form used by visible-link rewrite.
    assert out.entries[0].selector == 'css=a[href$="/kuzu-db/kuzu"]'
    # repo_url is absolute even though page hrefs are relative.
    assert out.entries[1].repo_url == "https://github.com/astral-sh/ruff"


@pytest.mark.asyncio
async def test_safe_trending_map_picks_period_from_query() -> None:
    page = _FakePage(url="https://github.com/trending?since=weekly", evaluate_return=_FIXTURE_ENTRIES)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.period == "weekly"


@pytest.mark.asyncio
async def test_safe_trending_map_evaluate_raises_returns_none() -> None:
    class _BrokenPage(_FakePage):
        async def evaluate(self, _script, *_args):  # noqa: ARG002
            raise RuntimeError("DOM gone")

    page = _BrokenPage(url="https://github.com/trending", evaluate_return=None)
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is None  # never raises; falls back to None


@pytest.mark.asyncio
async def test_safe_trending_map_empty_returns_empty_map_not_none() -> None:
    page = _FakePage(url="https://github.com/trending", evaluate_return=[])
    out = await _safe_trending_map(page, ScoutLimits())
    assert out is not None
    assert out.entries == ()
    assert out.period == "today"
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_browser_scout_trending.py
```

Expected: ImportError on `_safe_trending_map` (function doesn't exist yet).

- [ ] **Step 3: Implement**

In `showrunner/showrunner/browser_director.py`, find the `PageSnapshot` dataclass definition and add the `trending_map` field (after `repo_map`):

```python
    trending_map: "TrendingMap | None" = None
```

And add the forward import at the top of `browser_director.py` (the existing imports area — keep the import lazy or use `from __future__ import annotations` if already present):

```python
from .trending_map import TrendingMap  # ADD this near the other showrunner imports
```

In `showrunner/showrunner/browser_scout.py`, add right after the `_safe_repo_map` function:

```python
async def _safe_trending_map(page, limits: ScoutLimits) -> "TrendingMap | None":
    """Extract a TrendingMap from github.com/trending.

    Returns None for any non-trending URL or on any extraction error. The
    period (today/weekly/monthly) is read from the `since` query string;
    `today` is the GitHub default. The selector form mirrors the
    href-ends-with shape used by `_visible_link_target_for_url` so the
    director can swap a navigate cue for a click on the visible card.
    """
    from .trending_map import TrendingEntry, TrendingMap  # local: avoid cycle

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
        return TrendingMap(entries=(), period=period)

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
    return TrendingMap(entries=tuple(entries), period=period)
```

Modify `snapshot_page` in the same file to invoke `_safe_trending_map` and stash the result on the `PageSnapshot`:

```python
async def snapshot_page(page, limits: ScoutLimits = ScoutLimits()) -> PageSnapshot:
    title = await page.title()
    visible_text = await _safe_body_text(page)
    viewport_text = await _safe_viewport_text(page)
    viewport_elements = await _safe_viewport_elements(page, limits.max_viewport_elements)
    scroll_state = await _safe_scroll_state(page)
    buttons = await _safe_button_texts(page, limits.max_buttons)
    repo_map = await _safe_repo_map(page, limits)
    trending_map = await _safe_trending_map(page, limits)  # NEW
    return PageSnapshot(
        url=str(page.url),
        title=_clean_text(title),
        visible_text=_truncate(_clean_text(visible_text), limits.max_text_chars),
        viewport_text=_truncate(_clean_text(viewport_text), limits.max_viewport_text_chars),
        viewport_elements=tuple(viewport_elements),
        scroll_state=scroll_state,
        visible_buttons=tuple(_limit_unique((_clean_text(button) for button in buttons), limits.max_buttons)),
        repo_map=repo_map,
        trending_map=trending_map,  # NEW
    )
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_browser_scout_trending.py
cd showrunner && uv run pytest -q
```

Expected: trending tests 5 passed; full suite 700 passed (695 + 5 new). If any existing test that constructs `PageSnapshot(...)` directly fails due to the new required-positional field, fix by making `trending_map` default to `None` (the diff above already does this — verify).

- [ ] **Step 5: Report**

Report: modified `browser_director.py`, `browser_scout.py`; new test file. Tests: +5 new. Note any existing-test breakage you patched.

---

## Task 3: episode_capture.capture_trending

**Files:**
- Modify: `showrunner/showrunner/episode_capture.py` (add `TrendingBundle`, `capture_trending`)
- Create: `showrunner/tests/test_episode_capture_trending.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_episode_capture_trending.py`:

```python
"""Plan §7+§8 Task 3: capture_trending — single-navigation evidence for
the autonomous trending-browse transition.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.cues import BrowserCue
from showrunner.episode_capture import TrendingBundle, capture_trending
from showrunner.trending_map import TrendingEntry, TrendingMap


def _fake_snapshot(trending_map: TrendingMap) -> PageSnapshot:
    return PageSnapshot(
        url="https://github.com/trending",
        title="Trending repositories on GitHub today",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1000, "innerHeight": 800},
        visible_buttons=(),
        repo_map=None,
        trending_map=trending_map,
    )


@pytest.mark.asyncio
async def test_capture_trending_navigates_and_snapshots() -> None:
    tm = TrendingMap(
        entries=(
            TrendingEntry(
                repo_slug="a/one",
                repo_url="https://github.com/a/one",
                headline_text="a / one",
                description="x",
                selector='css=a[href$="/a/one"]',
                rank=1,
                language="Python",
            ),
        ),
        period="today",
    )
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(tm))

    bundle = await capture_trending(executor)

    assert isinstance(bundle, TrendingBundle)
    assert bundle.trending_url == "https://github.com/trending"
    assert bundle.map.entries == tm.entries
    # navigate cue fired exactly once, to /trending.
    executor.execute.assert_awaited_once()
    cue = executor.execute.await_args.args[0]
    assert isinstance(cue, BrowserCue)
    assert cue.op == "navigate"
    assert cue.target == "https://github.com/trending"


@pytest.mark.asyncio
async def test_capture_trending_returns_empty_map_when_snapshot_lacks_one() -> None:
    """A trending page that returned no entries (rare but possible — e.g.
    /trending mid-deploy) yields an empty TrendingMap, not a crash."""
    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=_fake_snapshot(TrendingMap(entries=(), period="today")))

    bundle = await capture_trending(executor)
    assert bundle.map.entries == ()
    assert bundle.map.period == "today"
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_capture_trending.py
```

Expected: ImportError on `capture_trending`/`TrendingBundle`.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/episode_capture.py`, near the existing `EvidenceBundle` definition, add:

```python
@dataclass(frozen=True)
class TrendingBundle:
    """One navigation's worth of github.com/trending evidence."""

    trending_url: str
    snapshot: PageSnapshot
    map: TrendingMap  # always present (may be empty); never None on the bundle


_TRENDING_URL = "https://github.com/trending"


async def capture_trending(executor) -> TrendingBundle:
    """Navigate (hidden) executor to /trending and return its TrendingMap.

    Returns a `TrendingBundle` whose `.map` is always set — when the page
    yielded no entries, `.map.entries == ()` (caller decides whether to
    fall back). Never raises capture errors; relies on `_safe_trending_map`
    swallowing playwright failures.
    """
    await executor.execute(BrowserCue(op="navigate", target=_TRENDING_URL))
    snapshot = await executor.snapshot()
    tm = snapshot.trending_map or TrendingMap(entries=(), period="today")
    logger.info(
        "episode.capture_trending entries=%s period=%s",
        len(tm.entries), tm.period,
    )
    return TrendingBundle(trending_url=_TRENDING_URL, snapshot=snapshot, map=tm)
```

Add at the top of the file:

```python
from .trending_map import TrendingMap
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_capture_trending.py
cd showrunner && uv run pytest -q
```

Expected: 2 trending capture tests pass; full suite 702 passed (700 + 2 new).

- [ ] **Step 5: Report**

Report: modified `episode_capture.py` (added `TrendingBundle`, `capture_trending`, `_TRENDING_URL`). Tests: +2 new.

---

## Task 4: link_peek module + respx test dep

**Files:**
- Create: `showrunner/showrunner/link_peek.py`
- Create: `showrunner/tests/test_link_peek.py`
- Modify: `showrunner/pyproject.toml` (add respx to dev deps)

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_link_peek.py`:

```python
"""Plan §7+§8 Task 4: peek_link — httpx fetch with size + time caps.

Uses respx to mock the network at the httpx transport layer. Every path
(200 HTML / timeout / non-HTML / 404 / exception) MUST return None or a
LinkPeek and MUST emit a log line — silent None is a bug.
"""

import asyncio
import logging

import httpx
import pytest
import respx

from showrunner.link_peek import LinkPeek, peek_link


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_happy_path_html() -> None:
    body = (
        "<html><head><title>Example Title</title>"
        "<meta name='description' content='Demo of the thing.'>"
        "</head><body><p>Hello world</p></body></html>"
    )
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=body)
    )
    peek = await peek_link("https://example.com/")
    assert isinstance(peek, LinkPeek)
    assert peek.title == "Example Title"
    assert "Demo of the thing." in peek.summary
    assert peek.final_url.startswith("https://example.com/")


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_non_html_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://api.example.com/data.json").mock(
        return_value=httpx.Response(200, headers={"content-type": "application/json"}, text="{}")
    )
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://api.example.com/data.json")
    assert peek is None
    assert any("link_peek_failed" in r.message and "non_html" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_http_error_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://example.com/404").mock(return_value=httpx.Response(404))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://example.com/404")
    assert peek is None
    assert any("link_peek_failed" in r.message and "http_error" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_timeout_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://slow.example.com/").mock(side_effect=httpx.TimeoutException("slow"))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://slow.example.com/", timeout_sec=0.05)
    assert peek is None
    assert any("link_peek_failed" in r.message and "timeout" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_exception_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    respx.get("https://bad.example.com/").mock(side_effect=RuntimeError("boom"))
    with caplog.at_level(logging.INFO):
        peek = await peek_link("https://bad.example.com/")
    assert peek is None
    assert any("link_peek_failed" in r.message and "exception" in r.message for r in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_truncates_to_max_bytes() -> None:
    huge = "<html><head><title>T</title></head><body>" + ("a" * 200_000) + "</body></html>"
    respx.get("https://big.example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=huge)
    )
    peek = await peek_link("https://big.example.com/", max_bytes=2048)
    assert peek is not None
    # Summary truncated to ≤400 chars regardless of body size.
    assert len(peek.summary) <= 400


@pytest.mark.asyncio
@respx.mock
async def test_peek_link_logs_start_and_done(caplog: pytest.LogCaptureFixture) -> None:
    body = "<html><head><title>Ok</title></head><body><p>x</p></body></html>"
    respx.get("https://ok.example.com/").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=body)
    )
    with caplog.at_level(logging.INFO):
        await peek_link("https://ok.example.com/")
    msgs = [r.message for r in caplog.records]
    assert any("link_peek_start" in m for m in msgs)
    assert any("link_peek_done" in m for m in msgs)
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_link_peek.py
```

Expected: ImportError on `showrunner.link_peek` AND/OR `respx` not installed.

- [ ] **Step 3: Implement**

Add `respx` to `showrunner/pyproject.toml` dev dependencies. Find the existing `[tool.uv.dev-dependencies]` or `[project.optional-dependencies].dev` block and append:

```toml
"respx>=0.21.1",
```

Install: `cd showrunner && uv sync` (runs automatically if uv is configured for auto-sync).

Create `showrunner/showrunner/link_peek.py`:

```python
"""Server-side link pre-fetcher for the episode author's curiosity beats.

httpx (NOT Playwright) — we want the fetch fast and cheap. SPA-rendered
pages will return shell HTML with a title but no useful body; that's
acceptable. The LLM sees `peek=None` for unfetchable links and authors
without them.

Every entry/exit emits a log line so an operator can grep one term and
see the whole lifecycle of every peek.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r'<meta\s+[^>]*name=["\']description["\'][^>]*content=["\']([^"\']*)["\']',
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class LinkPeek:
    title: str
    summary: str       # ≤400 chars, cleaned
    final_url: str     # after redirects


def _extract_title(body: str) -> str:
    m = _TITLE_RE.search(body)
    if not m:
        return ""
    return _WHITESPACE_RE.sub(" ", m.group(1)).strip()[:200]


def _extract_summary(body: str) -> str:
    """Prefer the <meta name=description>; fall back to first ~400 chars of
    visible body text (tags stripped, whitespace collapsed)."""
    m = _META_DESC_RE.search(body)
    if m:
        return _WHITESPACE_RE.sub(" ", m.group(1)).strip()[:400]
    text = _TAG_RE.sub(" ", body)
    return _WHITESPACE_RE.sub(" ", text).strip()[:400]


async def peek_link(
    url: str,
    *,
    timeout_sec: float = 1.0,
    max_bytes: int = 30_000,
) -> LinkPeek | None:
    """Fetch `url`. Return a LinkPeek on a 200 HTML response within budget,
    otherwise None. Never raises — exceptions become None with a log.
    """
    logger.info("episode.link_peek_start url=%s timeout_sec=%s", url, timeout_sec)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True) as client:
            resp = await client.get(url)
    except httpx.TimeoutException:
        logger.info(
            "episode.link_peek_failed url=%s reason=timeout elapsed_sec=%.3f",
            url, time.monotonic() - started,
        )
        return None
    except Exception as e:  # noqa: BLE001 - any network error is a None result
        logger.info(
            "episode.link_peek_failed url=%s reason=exception elapsed_sec=%.3f err=%s",
            url, time.monotonic() - started, str(e)[:80],
        )
        return None

    elapsed = time.monotonic() - started
    if resp.status_code != 200:
        logger.info(
            "episode.link_peek_failed url=%s reason=http_error_%s elapsed_sec=%.3f",
            url, resp.status_code, elapsed,
        )
        return None

    content_type = (resp.headers.get("content-type") or "").lower()
    if "html" not in content_type:
        logger.info(
            "episode.link_peek_failed url=%s reason=non_html ct=%s elapsed_sec=%.3f",
            url, content_type[:60], elapsed,
        )
        return None

    body = resp.text[:max_bytes]
    title = _extract_title(body)
    summary = _extract_summary(body)
    logger.info(
        "episode.link_peek_done url=%s status_code=%s chars=%s elapsed_sec=%.3f",
        url, resp.status_code, len(body), elapsed,
    )
    return LinkPeek(title=title, summary=summary, final_url=str(resp.url))
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_link_peek.py
cd showrunner && uv run pytest -q
```

Expected: 7 link_peek tests pass; full suite 709 passed (702 + 7 new).

- [ ] **Step 5: Report**

Report: created `link_peek.py` + test file; added `respx` to dev deps. Tests: +7 new.

---

## Task 5: episode_capture link pre-fetch attachment

**Files:**
- Modify: `showrunner/showrunner/episode_capture.py` (OutlineEntry +peek field; capture_repo parallel-prefetch)
- Modify: `showrunner/showrunner/episode_author.py` (`_build_author_payload` includes `peek` per outline entry)
- Modify: `showrunner/tests/test_episode_capture_trending.py` (extend with link-peek attach cases — same file, separate test functions)

- [ ] **Step 1: Write the failing tests**

Add to `showrunner/tests/test_episode_capture_trending.py` (append at end of file):

```python
# ─── link pre-fetch attachment ─────────────────────────────────────────

from unittest.mock import patch

from showrunner.episode_capture import CURIOSITY_KEYWORDS, OutlineEntry, capture_repo
from showrunner.link_peek import LinkPeek


def _outline_entry(order: int, text: str, *, kind: str = "link", section_id: str | None = None) -> OutlineEntry:
    return OutlineEntry(
        order=order,
        kind=kind,
        text=text,
        selector=f"text={text}",
        section_id=section_id,
        y_offset=float(order * 100),
    )


@pytest.mark.asyncio
async def test_capture_repo_attaches_peek_to_curiosity_links(monkeypatch: pytest.MonkeyPatch) -> None:
    """A link whose text matches the curiosity heuristic gets a peek attached.
    Non-matching links don't get a peek (None remains)."""
    # Force capture_repo's outline-extractor to return a known outline.
    fake_outline = (
        _outline_entry(0, "homepage"),
        _outline_entry(1, "Read this article"),       # not a curiosity keyword
        _outline_entry(2, "live demo", section_id="examples"),
        _outline_entry(3, "Code block", kind="code"),  # NON-link kind → never peeked
    )

    # Stub _extract_page_outline and _extract_readme_text from inside capture_repo.
    monkeypatch.setattr(
        "showrunner.episode_capture._extract_page_outline",
        AsyncMock(return_value=fake_outline),
    )
    monkeypatch.setattr(
        "showrunner.episode_capture._extract_readme_text",
        AsyncMock(return_value="# Example\nReadme body."),
    )

    async def fake_peek(url, **_kwargs):
        return LinkPeek(title=f"T:{url}", summary=f"S:{url}", final_url=url)

    monkeypatch.setattr("showrunner.episode_capture.peek_link", fake_peek)

    # Build a fake snapshot whose repo_map is non-None so bundle.is_repo == True.
    from showrunner.browser_director import RepoMap, RepoAnchor

    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=RepoMap(
            owner="owner", name="repo",
            anchors=(RepoAnchor(id="readme-root", label="README", selector="css=#readme-root", y_offset=0.0),),
            file_tree=(), about=None, homepage_url=None,
            package_files=(), has_docs_folder=False, has_examples_folder=False,
            activity=None,
        ),
        trending_map=None,
    )

    executor = MagicMock()
    executor.execute = AsyncMock(return_value=None)
    executor.snapshot = AsyncMock(return_value=snapshot)
    executor.page = MagicMock()  # used only by _extract_* which are stubbed

    bundle = await capture_repo(executor, "https://github.com/owner/repo")

    by_text = {e.text: e for e in bundle.outline}
    assert by_text["homepage"].peek is not None and by_text["homepage"].peek.title.startswith("T:")
    assert by_text["live demo"].peek is not None
    assert by_text["Read this article"].peek is None  # not curious
    assert by_text["Code block"].peek is None         # non-link kind


def test_curiosity_keywords_constant_exposed() -> None:
    """Document the exact heuristic so future authors can extend it safely."""
    assert "homepage" in CURIOSITY_KEYWORDS
    assert "demo" in CURIOSITY_KEYWORDS
    assert "playground" in CURIOSITY_KEYWORDS
    assert "live" in CURIOSITY_KEYWORDS
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_capture_trending.py::test_capture_repo_attaches_peek_to_curiosity_links tests/test_episode_capture_trending.py::test_curiosity_keywords_constant_exposed
```

Expected: ImportError on `CURIOSITY_KEYWORDS` or AttributeError on `OutlineEntry.peek`.

- [ ] **Step 3: Implement**

Modify `showrunner/showrunner/episode_capture.py`. At the top of the file, add:

```python
from .link_peek import LinkPeek, peek_link
```

Replace the existing `OutlineEntry` definition to add the `peek` field (keep all existing fields, append `peek` at the end with a default so old constructors still work):

```python
@dataclass(frozen=True)
class OutlineEntry:
    order: int
    kind: str                       # "heading" | "code" | "link" | "paragraph"
    text: str
    selector: str
    section_id: str | None = None
    y_offset: float = 0.0
    peek: LinkPeek | None = None     # NEW — populated for curiosity-matched links
```

Define the heuristic near the other module constants:

```python
CURIOSITY_KEYWORDS: frozenset[str] = frozenset({
    "homepage", "home page",
    "demo", "demos",
    "playground", "sandbox",
    "try", "try it", "try-it",
    "live", "live demo",
    "site", "website",
    "preview",
})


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


async def _attach_peeks(
    outline: tuple[OutlineEntry, ...],
    *,
    homepage_url: str | None,
    max_concurrent: int = 5,
) -> tuple[OutlineEntry, ...]:
    """Pre-fetch curiosity-matched links concurrently; attach peek per entry.

    Bounded by a semaphore so a link-dense outline can't fan out to dozens
    of parallel requests. Each peek_link call itself has a 1s timeout cap.
    """
    import asyncio

    sem = asyncio.Semaphore(max_concurrent)

    async def _peek_one(idx: int, e: OutlineEntry) -> tuple[int, LinkPeek | None]:
        if not _is_curiosity_link(e, homepage_url=homepage_url):
            return idx, None
        # The OutlineEntry.selector form is `css=a[href="https://..."]` —
        # extract the href so peek_link gets a real URL.
        href = _extract_href_from_selector(e.selector)
        if not href or not href.startswith(("http://", "https://")):
            return idx, None
        async with sem:
            result = await peek_link(href)
        return idx, result

    coros = [_peek_one(i, e) for i, e in enumerate(outline)]
    results = await asyncio.gather(*coros, return_exceptions=False)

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


_HREF_IN_SELECTOR_RE = re.compile(r'href=(?:"([^"]+)"|\'([^\']+)\')')


def _extract_href_from_selector(selector: str) -> str:
    m = _HREF_IN_SELECTOR_RE.search(selector or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip()
```

Add `import re` near the top of the file if not already imported.

Modify `capture_repo` to call `_attach_peeks` after the outline is extracted:

```python
async def capture_repo(
    executor,
    url: str,
    *,
    limits: ScoutLimits | None = None,
) -> EvidenceBundle:
    if limits is None:
        limits = ScoutLimits(
            max_text_chars=EPISODE_CAPTURE_MAX_TEXT_CHARS,
            max_repo_headings=EPISODE_CAPTURE_MAX_REPO_HEADINGS,
        )
    await executor.execute(BrowserCue(op="navigate", target=url))
    snapshot = await executor.snapshot(limits=limits)
    readme_text = await _extract_readme_text(executor.page)
    outline = await _extract_page_outline(executor.page)
    # NEW — pre-fetch curiosity links (homepage/demo/playground/live/site/preview)
    homepage_url = snapshot.repo_map.homepage_url if snapshot.repo_map else None
    outline = await _attach_peeks(outline, homepage_url=homepage_url)
    bundle = EvidenceBundle(
        repo_url=url,
        snapshot=snapshot,
        readme_text=readme_text,
        outline=outline,
    )
    logger.info(
        "episode.capture url=%s is_repo=%s readme_chars=%s outline_entries=%s anchors=%s elements=%s peeks=%s",
        url,
        bundle.is_repo,
        len(readme_text),
        len(outline),
        len(bundle.anchors),
        len(bundle.viewport_elements),
        sum(1 for e in outline if e.peek is not None),
    )
    return bundle
```

Note: `executor.snapshot` in the current code is called as `await executor.snapshot(limits=limits)`. Some test doubles instead define `snapshot()` without kwargs. If `capture_repo`'s production behavior already calls with `limits=limits`, leave it. Otherwise drop the kwarg to match.

Modify `showrunner/showrunner/episode_author.py` `_build_author_payload` to include the peek field per outline entry:

```python
def _build_author_payload(bundle: EvidenceBundle, *, memory: str = "") -> dict:
    activity = bundle.activity
    return {
        "repo_url": bundle.repo_url,
        "is_repo": bundle.is_repo,
        "about": bundle.about,
        "homepage_url": bundle.homepage_url,
        "readme": bundle.readme_text,
        "outline": [
            {
                "order": e.order,
                "kind": e.kind,
                "text": e.text,
                "section_id": e.section_id,
                "y": e.y_offset,
                "peek": (
                    {"title": e.peek.title, "summary": e.peek.summary, "final_url": e.peek.final_url}
                    if e.peek is not None else None
                ),
            }
            for e in bundle.outline
        ],
        "anchors": [{"id": a.id, "label": a.label} for a in bundle.anchors],
        "file_tree": [{"name": f.name, "kind": f.kind} for f in bundle.file_tree],
        "package_files": list(bundle.package_files),
        "activity": (
            {
                "last_commit_text": activity.last_commit_text,
                "open_issues_text": activity.open_issues_text,
                "open_prs_text": activity.open_prs_text,
                "releases_text": activity.releases_text,
            }
            if activity is not None
            else None
        ),
        "memory": memory,
    }
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_capture_trending.py
cd showrunner && uv run pytest -q
```

Expected: 2 new tests pass; full suite 711 passed (709 + 2 new).

If `test_episode_author.py` existing tests fail because the payload shape changed (new `peek` field), fix the affected fixtures by adding `peek=None` to outline entries OR by changing expected payload assertions to be subset-of rather than equal-to.

- [ ] **Step 5: Report**

Report: modified `episode_capture.py`, `episode_author.py`; added 2 tests. Tests: +2 new (4 total in trending capture file). Note any payload-shape test fixes.

---

## Task 6: episode_author.CUE_INTENT_KINDS += "visit_link"

**Files:**
- Modify: `showrunner/showrunner/episode_author.py` (extend `CUE_INTENT_KINDS`, extend `CueIntent`, extend `_parse_cue_intent`)
- Modify: `showrunner/tests/test_episode_author.py` (new test cases — same file, separate functions)

- [ ] **Step 1: Write the failing tests**

Add to `showrunner/tests/test_episode_author.py` (append):

```python
# ─── visit_link cue_intent kind (Plan §7+§8 Task 6) ────────────────────

from showrunner.episode_author import CUE_INTENT_KINDS, CueIntent, _parse_cue_intent


def test_visit_link_is_an_allowed_cue_intent_kind() -> None:
    assert "visit_link" in CUE_INTENT_KINDS


def test_parse_cue_intent_preserves_visit_link_url() -> None:
    parsed = _parse_cue_intent({
        "kind": "visit_link",
        "text": "tinyspeck.com",
        "anchor": "their actual homepage",
        "visit_link_url": "https://tinyspeck.com",
    })
    assert parsed is not None
    assert parsed.kind == "visit_link"
    assert parsed.text == "tinyspeck.com"
    assert parsed.anchor == "their actual homepage"
    assert parsed.visit_link_url == "https://tinyspeck.com"


def test_parse_cue_intent_visit_link_missing_url_defaults_empty() -> None:
    parsed = _parse_cue_intent({"kind": "visit_link", "text": "x"})
    assert parsed is not None
    assert parsed.visit_link_url == ""


def test_cue_intent_default_visit_link_url_is_empty_for_other_kinds() -> None:
    ci = CueIntent(kind="quote", text="hello")
    assert ci.visit_link_url == ""
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_author.py::test_visit_link_is_an_allowed_cue_intent_kind tests/test_episode_author.py::test_parse_cue_intent_preserves_visit_link_url tests/test_episode_author.py::test_parse_cue_intent_visit_link_missing_url_defaults_empty tests/test_episode_author.py::test_cue_intent_default_visit_link_url_is_empty_for_other_kinds
```

Expected: failures with `"visit_link" not in CUE_INTENT_KINDS` and `AttributeError: 'CueIntent' object has no attribute 'visit_link_url'`.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/episode_author.py`:

```python
CUE_INTENT_KINDS = frozenset({"quote", "item", "link", "section", "visit_link"})


@dataclass(frozen=True)
class CueIntent:
    kind: str
    text: str
    anchor: str = ""
    visit_link_url: str = ""    # NEW — only populated when kind="visit_link"


def _parse_cue_intent(item: object) -> CueIntent | None:
    if not isinstance(item, dict):
        return None
    kind = str(item.get("kind") or "").strip().lower()
    text = str(item.get("text") or "").strip()
    if kind not in CUE_INTENT_KINDS or not text:
        return None
    anchor = str(item.get("anchor") or "").strip()
    visit_link_url = str(item.get("visit_link_url") or "").strip() if kind == "visit_link" else ""
    return CueIntent(kind=kind, text=text, anchor=anchor, visit_link_url=visit_link_url)
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_author.py
cd showrunner && uv run pytest -q
```

Expected: existing episode_author tests still pass; 4 new tests pass; full suite 715 passed (711 + 4 new).

- [ ] **Step 5: Report**

Report: modified `episode_author.py` (CUE_INTENT_KINDS, CueIntent, _parse_cue_intent). Tests: +4 new.

---

## Task 7: episode_grounder maps visit_link to click+wait+back

**Files:**
- Modify: `showrunner/showrunner/episode_grounder.py` (visit_link → deterministic cue pair; mailto/javascript rejection)
- Create: `showrunner/tests/test_episode_grounder_visit_link.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_episode_grounder_visit_link.py`:

```python
"""Plan §7+§8 Task 7: visit_link → deterministic click+wait+back cues.

The LLM only declares "I want to visit this link." The grounder does the
mechanical work: click cue on scene N (or new_tab for off-host), short
wait/wander for narration on destination, and a back cue on scene N+1
anchored to the opening word so the avatar lands back on the repo before
N+1's first authored cue fires. If visit_link is on the LAST scene, the
back cue is appended to the SAME scene anchored late.
"""

import pytest

from showrunner.episode_author import CueIntent, EpisodePlan, Scene, Verdict
from showrunner.episode_capture import EvidenceBundle, OutlineEntry
from showrunner.browser_director import PageSnapshot
from showrunner.episode_grounder import ground_episode


def _bundle_with_link(href: str = "https://example.com/", *, text: str = "live demo") -> EvidenceBundle:
    outline = (
        OutlineEntry(
            order=0,
            kind="link",
            text=text,
            selector=f'css=a[href="{href}"]',
            section_id=None,
            y_offset=0.0,
        ),
    )
    snapshot = PageSnapshot(
        url="https://github.com/owner/repo",
        title="owner / repo",
        visible_text="",
        viewport_text="",
        viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(),
        repo_map=None,
        trending_map=None,
    )
    return EvidenceBundle(
        repo_url="https://github.com/owner/repo",
        snapshot=snapshot,
        readme_text="",
        outline=outline,
    )


def _plan_two_scenes_visit_first() -> EpisodePlan:
    return EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration="Let's see their actual homepage. Quick detour.",
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="live demo",
                        anchor="their actual homepage",
                        visit_link_url="https://example.com/",
                    ),
                ),
            ),
            Scene(
                beat="verdict",
                narration="Back to the repo. The verdict is 28 out of 100.",
                cue_intents=(),
            ),
        ),
        verdict=Verdict(score=28, line="28 out of 100."),
    )


def _plan_visit_on_last_scene() -> EpisodePlan:
    return EpisodePlan(
        scenes=(
            Scene(
                beat="verdict",
                narration="One more look at their homepage, then the verdict.",
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="live demo",
                        anchor="their homepage",
                        visit_link_url="https://example.com/",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=28, line="28 out of 100."),
    )


def test_visit_link_emits_click_on_scene_n_and_back_on_scene_n_plus_1() -> None:
    plan = _plan_two_scenes_visit_first()
    bundle = _bundle_with_link()
    segments = ground_episode(plan, bundle)
    # Scene 0 must have at least one click (or new_tab) cue from the visit_link mapping.
    ops_n0 = [c.cue.op for c in segments[0].cues]
    assert "click" in ops_n0 or "new_tab" in ops_n0
    # Scene 1 must have a back cue prepended (first cue is "back").
    ops_n1 = [c.cue.op for c in segments[1].cues]
    assert ops_n1[0] == "back"


def test_visit_link_on_last_scene_appends_back_to_same_scene() -> None:
    plan = _plan_visit_on_last_scene()
    bundle = _bundle_with_link()
    segments = ground_episode(plan, bundle)
    ops = [c.cue.op for c in segments[0].cues]
    # Click first (or new_tab), then back appended to the SAME scene.
    assert "click" in ops or "new_tab" in ops
    assert "back" in ops or "close_tab" in ops
    assert ops.index("back" if "back" in ops else "close_tab") > 0


def test_visit_link_with_mailto_url_is_rejected() -> None:
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration="Email the maintainer? Sure, here's the address.",
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="contact",
                        anchor="email the maintainer",
                        visit_link_url="mailto:dev@example.com",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="20 out of 100."),
    )
    bundle = _bundle_with_link(href="mailto:dev@example.com", text="contact")
    segments = ground_episode(plan, bundle)
    # No click / new_tab / back resulting from visit_link — the cue is dropped.
    ops = [c.cue.op for c in segments[0].cues]
    assert "click" not in ops and "new_tab" not in ops and "back" not in ops


def test_visit_link_with_javascript_url_is_rejected() -> None:
    plan = EpisodePlan(
        scenes=(
            Scene(
                beat="examples",
                narration="The big shiny play button — sure, let's see.",
                cue_intents=(
                    CueIntent(
                        kind="visit_link", text="play",
                        anchor="big shiny play button",
                        visit_link_url="javascript:doSomething()",
                    ),
                ),
            ),
        ),
        verdict=Verdict(score=20, line="20 out of 100."),
    )
    bundle = _bundle_with_link(href="javascript:doSomething()", text="play")
    segments = ground_episode(plan, bundle)
    ops = [c.cue.op for c in segments[0].cues]
    assert "click" not in ops and "new_tab" not in ops and "back" not in ops
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_grounder_visit_link.py
```

Expected: 4 failures — grounder doesn't recognize `visit_link` yet, so cues for those scenes are missing the expected click/back ops.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/episode_grounder.py`, locate the function that maps `CueIntent` → grounded `SegmentCue`s for a single scene (likely `_ground_scene` or `_intents_to_cues` — read the file to find the actual name; the pattern below is what to inject).

Add a helper at module scope:

```python
def _is_safe_visit_url(url: str) -> bool:
    """Reject mailto:, javascript:, data:, and other non-navigable schemes.
    Visit cues must produce a real page load that the avatar can `back` from."""
    u = (url or "").strip().lower()
    if not u:
        return False
    if u.startswith(("mailto:", "javascript:", "data:", "tel:", "sms:")):
        return False
    return u.startswith(("http://", "https://", "/"))


def _is_off_host(url: str, current_repo_url: str) -> bool:
    """True if `url` opens a different host than `current_repo_url`.
    Off-host links use new_tab+close_tab; on-host use click+back."""
    from urllib.parse import urlparse
    try:
        target_host = urlparse(url).netloc.lower()
        current_host = urlparse(current_repo_url).netloc.lower()
    except Exception:  # noqa: BLE001
        return True
    return target_host != "" and target_host != current_host
```

Where the grounder loops over `scene.cue_intents`, add the `visit_link` branch and stash a "needs_back" marker on the per-scene return so the outer `ground_episode` loop can prepend `back` to the next scene:

```python
# Inside the per-scene grounding (where each CueIntent is mapped to a SegmentCue):
if intent.kind == "visit_link":
    url = intent.visit_link_url or ""
    if not _is_safe_visit_url(url):
        # Drop the cue entirely; the narration still plays.
        continue
    selector = _resolve_link_selector(intent, bundle)  # reuse existing link resolver
    if selector is None:
        continue
    if _is_off_host(url, bundle.repo_url):
        cues_out.append(SegmentCue(
            anchor=intent.anchor or intent.text,
            cue=BrowserCue(op="new_tab", target=url),
        ))
        needs_back_op = "close_tab"
    else:
        cues_out.append(SegmentCue(
            anchor=intent.anchor or intent.text,
            cue=BrowserCue(op="click", target=selector),
        ))
        needs_back_op = "back"
    # Mark the scene so the outer ground_episode prepends `needs_back_op`
    # to the next scene (or appends to THIS scene if last).
    scene_needs_back = needs_back_op
    continue
```

In the outer `ground_episode` function, accumulate `scene_needs_back` per scene and apply it when assembling the next scene's cue list:

```python
def ground_episode(plan: EpisodePlan, bundle: EvidenceBundle) -> list[SegmentPlan]:
    segments: list[SegmentPlan] = []
    pending_back_op: str | None = None  # carries from scene N to scene N+1

    for idx, scene in enumerate(plan.scenes):
        is_last = (idx == len(plan.scenes) - 1)
        seg_cues, scene_needs_back = _ground_scene_cues(scene, bundle)

        # If a prior scene asked for a `back` cue, prepend it as the first
        # cue of THIS scene, anchored to the opening 2-3 words of narration.
        if pending_back_op is not None:
            opening_anchor = _opening_anchor(scene.narration)
            seg_cues = [SegmentCue(anchor=opening_anchor, cue=BrowserCue(op=pending_back_op))] + list(seg_cues)
            pending_back_op = None

        # If THIS scene asked for back AND it's the last scene, append it now
        # anchored to the final words so the avatar lands back before the verdict.
        if scene_needs_back is not None:
            if is_last:
                tail_anchor = _tail_anchor(scene.narration)
                seg_cues = list(seg_cues) + [SegmentCue(anchor=tail_anchor, cue=BrowserCue(op=scene_needs_back))]
            else:
                pending_back_op = scene_needs_back

        segments.append(SegmentPlan(
            title=scene.beat or f"scene_{idx}",
            narration=scene.narration,
            cues=tuple(seg_cues),
            source="episode",
        ))

    return segments


def _opening_anchor(narration: str) -> str:
    """First 2-3 words — back-cue fires as the avatar starts speaking."""
    words = (narration or "").split()
    return " ".join(words[:3]) if words else ""


def _tail_anchor(narration: str) -> str:
    """Last 2-3 words — back-cue fires as the avatar finishes."""
    words = (narration or "").split()
    return " ".join(words[-3:]) if words else ""
```

If `_ground_scene_cues` or `_resolve_link_selector` don't already exist with those names, locate the actual helper that does anchor-text resolution in `episode_grounder.py` and reuse it; the structural change above is what matters.

Add the import:

```python
from .cues import BrowserCue
from .segment_plan import SegmentCue, SegmentPlan
```

(Should already be there; verify.)

Log:

```python
logger.info(
    "autonomous_loop.visit_link_grounded scene_id=%s url=%s op_pair=(%s,%s)",
    idx, url, ("click" if not _is_off_host(url, bundle.repo_url) else "new_tab"),
    needs_back_op,
)
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_grounder_visit_link.py
cd showrunner && uv run pytest -q
```

Expected: 4 visit_link tests pass; full suite 719 passed (715 + 4 new).

- [ ] **Step 5: Report**

Report: modified `episode_grounder.py` (visit_link branch, _is_safe_visit_url, _is_off_host, ground_episode back-threading). Tests: +4 new. Note the actual helper names you found in the file vs the names assumed above.

---

## Task 8: episode_transitions.py (4 transition authors + dispatch)

**Files:**
- Create: `showrunner/showrunner/episode_transitions.py`
- Create: `showrunner/tests/test_episode_transitions.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_episode_transitions.py`:

```python
"""Plan §7+§8 Task 8: author_transition dispatches to one of 4 prompt
builders by TransitionKind. Each returns 1-2 Scenes with page-changing
cue_intents. On any author/parse failure → template fallback."""

import json
from unittest.mock import AsyncMock

import pytest

from showrunner.episode_transitions import (
    TransitionContext,
    TransitionKind,
    author_transition,
)
from showrunner.show_ledger import EpisodeSummary
from showrunner.trending_map import TrendingEntry, TrendingMap


class _StubClient:
    """Minimal SceneTextClient double — only `complete` is used by transitions."""

    def __init__(self, response: str):
        self._response = response
        self.calls: list[dict] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append({"system": system, "messages": messages})
        return self._response


def _direct_ack_ctx() -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.DIRECT_ACK,
        submitter=None,
        target_repo_slug="astral-sh/ruff",
        target_repo_url="https://github.com/astral-sh/ruff",
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=None,
        memory="",
    )


def _google_ack_ctx() -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.GOOGLE_ACK,
        submitter="alex",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=None,
        memory="",
    )


def _callback_ctx(submitters=("ari",)) -> TransitionContext:
    return TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter=submitters[0],
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=EpisodeSummary(
            repo="vercel/next.js", score=28, verdict_line="Investor theater. 28 out of 100.",
            beats=("claim", "install", "verdict"), submitter="ari",
        ),
        collapsed_submitters=tuple(submitters),
        trending_map=None,
        memory="",
    )


def _trending_browse_ctx() -> TransitionContext:
    entries = (
        TrendingEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="kuzu-db / kuzu", description="Graph DB",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),
        TrendingEntry(
            repo_slug="astral-sh/ruff", repo_url="https://github.com/astral-sh/ruff",
            headline_text="astral-sh / ruff", description="Fast Python linter",
            selector='css=a[href$="/astral-sh/ruff"]', rank=2, language="Rust",
        ),
    )
    return TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None,
        target_repo_slug=None,
        target_repo_url=None,
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=TrendingMap(entries=entries, period="today"),
        memory="",
    )


@pytest.mark.asyncio
async def test_direct_ack_returns_one_scene_with_navigate_cue() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "ack",
            "narration": "We're going to ruff. The receipts decide this one.",
            "cue_intents": [
                {"kind": "section", "text": "ruff", "anchor": "going to ruff"},
            ],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].cue_intents[0].kind == "section"
    # System prompt must mention the kind so the LLM picks the right voice.
    assert any("direct" in c["system"].lower() or "DIRECT_ACK" in c["system"]
               for c in client.calls)


@pytest.mark.asyncio
async def test_google_ack_returns_one_scene_with_search_then_click() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "ack",
            "narration": (
                "alex dropped vercel slash next dot js. Let's let the search "
                "engine do the navigating for once."
            ),
            "cue_intents": [
                {"kind": "item", "text": "next.js", "anchor": "navigating"},
            ],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _google_ack_ctx())
    assert len(scenes) == 1
    assert "alex" in scenes[0].narration.lower()


@pytest.mark.asyncio
async def test_callback_scene_names_the_prior_submitter() -> None:
    raw = json.dumps({
        "scenes": [{
            "beat": "callback",
            "narration": "ari, we already did this one. 28 out of 100. Moving on.",
            "cue_intents": [],
        }],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _callback_ctx())
    assert len(scenes) == 1
    assert "ari" in scenes[0].narration.lower()


@pytest.mark.asyncio
async def test_trending_browse_returns_two_scenes_browse_then_pick() -> None:
    raw = json.dumps({
        "scenes": [
            {"beat": "browse", "narration": "Chat is quiet. Let's see what's hot.",
             "cue_intents": [{"kind": "section", "text": "trending", "anchor": "what's hot"}]},
            {"beat": "pick", "narration": "kuzu-db / kuzu — graph DB. Worth a look.",
             "cue_intents": [{"kind": "item", "text": "kuzu-db / kuzu", "anchor": "worth a look"}]},
        ],
    })
    client = _StubClient(raw)
    scenes = await author_transition(client, _trending_browse_ctx())
    assert len(scenes) == 2


@pytest.mark.asyncio
async def test_unparseable_response_falls_back_to_template() -> None:
    """If the LLM returns garbage, author_transition must return a templated
    scene rather than raising, so the page transition still fires."""
    client = _StubClient("not json at all { broken")
    scenes = await author_transition(client, _direct_ack_ctx())
    # Template fallback: still one scene, still has cue_intents, narration non-empty.
    assert len(scenes) == 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_client_raises_falls_back_to_template() -> None:
    class _Boom:
        async def complete(self, **_kw):
            raise RuntimeError("API down")

    scenes = await author_transition(_Boom(), _direct_ack_ctx())
    assert len(scenes) == 1
    assert scenes[0].narration.strip() != ""
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_transitions.py
```

Expected: ImportError on `showrunner.episode_transitions`.

- [ ] **Step 3: Implement**

Create `showrunner/showrunner/episode_transitions.py`:

```python
"""Mini-episode authors for the 4 transition kinds.

Each is a one-shot LLM call (NOT streamed) producing 1-2 Scenes with
page-changing cue_intents. All four prompts inherit SHOW_VOICE from
show_voice.py so transition narration matches roast narration.

CALLBACK is never returned as a primary source kind by the loop's
selector — it's invoked from Phase B to produce a prepended scene that
acknowledges duplicate chat submissions before the primary transition
runs.

On any author/parse failure, the dispatch returns a templated scene so
the page transition still fires. The template strings are intentionally
short and bouncer-voiced (no presenter-prose) — they're only seen when
the real LLM call failed.
"""

from __future__ import annotations

import enum
import json
import logging
from dataclasses import dataclass

from .episode_author import (
    EpisodeAuthorError,
    Scene,
    _loads_object,
    _parse_scene_dict,
)
from .show_ledger import EpisodeSummary
from .show_voice import SHOW_VOICE
from .trending_map import TrendingMap

logger = logging.getLogger(__name__)


class TransitionKind(str, enum.Enum):
    DIRECT_ACK = "direct_ack"
    GOOGLE_ACK = "google_ack"
    CALLBACK = "callback"
    TRENDING_BROWSE = "trending_browse"


@dataclass(frozen=True)
class TransitionContext:
    kind: TransitionKind
    submitter: str | None
    target_repo_slug: str | None
    target_repo_url: str | None
    prior_summary: EpisodeSummary | None
    collapsed_submitters: tuple[str, ...]
    trending_map: TrendingMap | None
    memory: str


_SYSTEM_HEADERS: dict[TransitionKind, str] = {
    TransitionKind.DIRECT_ACK: (
        "You are the host of Repo Roast Court. Author ONE transition scene that "
        "moves the avatar into the next repo. Kind: DIRECT_ACK. The visible "
        "browser will navigate at the end of this narration; your job is the "
        "one-line bouncer take that bridges into the roast. 18-22 seconds of "
        "speech. End with a `section` or `item` cue_intent anchored late."
    ),
    TransitionKind.GOOGLE_ACK: (
        "You are the host of Repo Roast Court. Author ONE transition scene that "
        "narrates a Google-search handoff. Kind: GOOGLE_ACK. The browser opens "
        "a new tab, types the repo name, and clicks the result. Your narration "
        "covers the search motion — 18-22 seconds, bouncer voice, mention the "
        "submitter by name. End with an `item` cue_intent anchored late."
    ),
    TransitionKind.CALLBACK: (
        "You are the host of Repo Roast Court. The chat user(s) submitted a "
        "repo we already roasted. Author ONE short callback scene (10-14 sec) "
        "that names the submitter(s), references the prior verdict in one "
        "phrase, and moves on. No new roast — this is acknowledgement only. "
        "NO page-changing cue (the primary transition handles that)."
    ),
    TransitionKind.TRENDING_BROWSE: (
        "You are the host of Repo Roast Court. Chat is quiet. Author TWO "
        "scenes: (1) a 18-22s browse scene that lands the avatar on "
        "github.com/trending, (2) a 16-20s pick scene that names the chosen "
        "repo by its headline_text and ends with an `item` cue on that exact "
        "headline so the click lands on the card. Pick from the supplied "
        "trending_map — do NOT invent a repo not in the list."
    ),
}


_TEMPLATE_FALLBACKS: dict[TransitionKind, str] = {
    TransitionKind.DIRECT_ACK: (
        "Next one is up. The receipts decide this fast — install command, examples, "
        "and whether the README is honest about what runs."
    ),
    TransitionKind.GOOGLE_ACK: (
        "{submitter} dropped a repo. Let's let the search engine do the navigating "
        "for once. Pitch versus product on stream, one URL away."
    ),
    TransitionKind.CALLBACK: (
        "{submitters_list} — we already did this one. Score stands. Moving on."
    ),
    TransitionKind.TRENDING_BROWSE: (
        "Chat is quiet. Let's see what's hot today — receipts decide which one earns a beat."
    ),
}


def _build_user_payload(ctx: TransitionContext) -> dict:
    payload: dict = {
        "kind": ctx.kind.value,
        "submitter": ctx.submitter,
        "target_repo_slug": ctx.target_repo_slug,
        "target_repo_url": ctx.target_repo_url,
        "memory": ctx.memory,
    }
    if ctx.kind is TransitionKind.CALLBACK and ctx.prior_summary is not None:
        payload["prior_summary"] = {
            "repo": ctx.prior_summary.repo,
            "score": ctx.prior_summary.score,
            "verdict_line": ctx.prior_summary.verdict_line,
        }
        payload["collapsed_submitters"] = list(ctx.collapsed_submitters[:3])
    if ctx.kind is TransitionKind.TRENDING_BROWSE and ctx.trending_map is not None:
        payload["trending_entries"] = [
            {
                "rank": e.rank, "repo_slug": e.repo_slug,
                "headline_text": e.headline_text,
                "description": e.description, "language": e.language,
            }
            for e in ctx.trending_map.entries[:15]  # cap to first 15 for prompt size
        ]
        payload["trending_period"] = ctx.trending_map.period
    return payload


def _parse_response(raw: str, kind: TransitionKind) -> tuple[Scene, ...]:
    data = _loads_object(raw)
    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list):
        raise EpisodeAuthorError("transition response requires a 'scenes' list")
    scenes: list[Scene] = []
    for chunk in raw_scenes:
        s = _parse_scene_dict(chunk)
        if s is not None:
            scenes.append(s)
    if not scenes:
        raise EpisodeAuthorError("transition produced no usable scenes")
    if kind is TransitionKind.TRENDING_BROWSE and len(scenes) < 2:
        raise EpisodeAuthorError("trending_browse must produce 2 scenes")
    return tuple(scenes)


def _template_scene(ctx: TransitionContext) -> Scene:
    template = _TEMPLATE_FALLBACKS[ctx.kind]
    submitter = ctx.submitter or "they"
    submitters_list = ", ".join(ctx.collapsed_submitters[:3]) or submitter
    narration = template.format(submitter=submitter, submitters_list=submitters_list)
    # Cue intent depends on kind — keep it minimal but page-changing where applicable.
    cue_intents: tuple = ()
    if ctx.kind in (TransitionKind.DIRECT_ACK, TransitionKind.GOOGLE_ACK):
        cue_intents = ()  # the loop's nav_scene cue carries the navigate; template just speaks
    return Scene(beat=ctx.kind.value, narration=narration, cue_intents=cue_intents)


async def author_transition(client, ctx: TransitionContext) -> tuple[Scene, ...]:
    """Dispatch to the kind-specific prompt; on any failure, return template."""
    system = _SYSTEM_HEADERS[ctx.kind] + "\n\n" + SHOW_VOICE
    payload = _build_user_payload(ctx)

    try:
        raw = await client.complete(
            system=system,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
    except Exception as e:  # noqa: BLE001 - transitions must never raise to the loop
        logger.warning(
            "episode.transition_authored kind=%s status=client_raise err=%s",
            ctx.kind.value, str(e)[:120],
        )
        return (_template_scene(ctx),)

    try:
        scenes = _parse_response(raw, ctx.kind)
    except EpisodeAuthorError as e:
        logger.warning(
            "episode.transition_authored kind=%s status=parse_failed err=%s raw=%r",
            ctx.kind.value, str(e)[:120], raw[:200],
        )
        return (_template_scene(ctx),)

    logger.info(
        "episode.transition_authored kind=%s status=ok scenes=%s",
        ctx.kind.value, len(scenes),
    )
    return scenes
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_transitions.py
cd showrunner && uv run pytest -q
```

Expected: 6 transition tests pass; full suite 725 passed (719 + 6 new).

- [ ] **Step 5: Report**

Report: created `episode_transitions.py` + test file. Tests: +6 new.

---

## Task 9: episode_pipeline.produce_trending_pick

**Files:**
- Modify: `showrunner/showrunner/episode_pipeline.py` (add `produce_trending_pick`)
- Create: `showrunner/tests/test_episode_pipeline_trending_pick.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_episode_pipeline_trending_pick.py`:

```python
"""Plan §7+§8 Task 9: produce_trending_pick — wraps capture_trending +
author_transition(TRENDING_BROWSE) and returns (chosen_entry, pick_scene).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from showrunner.episode_pipeline import produce_trending_pick
from showrunner.trending_map import TrendingEntry, TrendingMap


def _entry(rank: int, slug: str) -> TrendingEntry:
    return TrendingEntry(
        repo_slug=slug, repo_url=f"https://github.com/{slug}",
        headline_text=slug, description="x",
        selector=f'css=a[href$="/{slug}"]', rank=rank, language="Python",
    )


@pytest.mark.asyncio
async def test_produce_trending_pick_returns_entry_and_pick_scene(monkeypatch: pytest.MonkeyPatch) -> None:
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")

    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=tm)

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        return (
            Scene(beat="browse", narration="Chat is quiet. Let's see what's hot.", cue_intents=()),
            Scene(
                beat="pick", narration="a/one — graph DB. Worth a look.",
                cue_intents=(CueIntent(kind="item", text="a/one", anchor="worth a look"),),
            ),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is not None
    entry, scene = result
    assert entry.repo_slug == "a/one"
    assert scene.beat == "pick"


@pytest.mark.asyncio
async def test_produce_trending_pick_returns_none_on_empty_map(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        empty = TrendingMap(entries=(), period="today")
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=empty,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=empty)

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)
    # author_transition not called since we bail early.

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is None


@pytest.mark.asyncio
async def test_produce_trending_pick_falls_back_to_rank1_on_invalid_pick(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the author's pick-scene names a slug not in the map, we pick rank 1."""
    tm = TrendingMap(entries=(_entry(1, "a/one"), _entry(2, "b/two")), period="today")

    async def fake_capture(executor):
        from showrunner.episode_capture import TrendingBundle
        from showrunner.browser_director import PageSnapshot
        snap = PageSnapshot(
            url="https://github.com/trending", title="t",
            visible_text="", viewport_text="", viewport_elements=(),
            scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
            visible_buttons=(), repo_map=None, trending_map=tm,
        )
        return TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=tm)

    async def fake_author(client, ctx):
        from showrunner.episode_author import Scene, CueIntent
        return (
            Scene(beat="browse", narration="Let's see.", cue_intents=()),
            Scene(
                beat="pick", narration="zzz/notreal — looks fun.",
                cue_intents=(CueIntent(kind="item", text="zzz/notreal", anchor="looks fun"),),
            ),
        )

    monkeypatch.setattr("showrunner.episode_pipeline.capture_trending", fake_capture)
    monkeypatch.setattr("showrunner.episode_pipeline.author_transition", fake_author)

    result = await produce_trending_pick(executor=MagicMock(), client=MagicMock(), memory="")
    assert result is not None
    entry, _ = result
    assert entry.repo_slug == "a/one"  # rank-1 deterministic fallback
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_episode_pipeline_trending_pick.py
```

Expected: ImportError on `produce_trending_pick`.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/episode_pipeline.py`, add at the bottom:

```python
from .episode_capture import capture_trending
from .episode_transitions import TransitionContext, TransitionKind, author_transition
from .trending_map import TrendingEntry, TrendingMap


def _pick_entry_from_scene(scenes, tm: TrendingMap) -> TrendingEntry | None:
    """Find the trending entry the pick-scene's narration/cue_intents refer to.
    Falls back to None if no match; caller picks rank 1 as deterministic fallback.
    """
    if not scenes or not tm.entries:
        return None
    pick = scenes[-1]  # by contract, the pick scene is the LAST scene
    # Match by cue_intent text or by headline_text substring in narration.
    cue_texts = {ci.text.lower() for ci in pick.cue_intents}
    narration_lower = pick.narration.lower()
    for entry in tm.entries:
        if entry.headline_text.lower() in cue_texts:
            return entry
        if entry.repo_slug.lower() in cue_texts:
            return entry
        if entry.repo_slug.lower() in narration_lower:
            return entry
    return None


async def produce_trending_pick(
    executor,
    client,
    memory: str,
) -> tuple[TrendingEntry, Scene] | None:
    """Capture /trending → author BROWSE+PICK → return (chosen_entry, pick_scene).

    Returns None when:
    - the trending map is empty after capture (no entries to pick from)
    - the author returned no usable scenes (template fallback would have a single
      scene but no entry naming; we don't pick blind from a template).
    """
    bundle = await capture_trending(executor)
    if not bundle.map.entries:
        logger.info("episode.trending_pick_empty_map")
        return None
    ctx = TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None,
        target_repo_slug=None,
        target_repo_url=None,
        prior_summary=None,
        collapsed_submitters=(),
        trending_map=bundle.map,
        memory=memory,
    )
    scenes = await author_transition(client, ctx)
    if not scenes:
        return None
    entry = _pick_entry_from_scene(scenes, bundle.map)
    if entry is None:
        entry = bundle.map.entries[0]  # rank-1 deterministic fallback
        logger.info(
            "episode.trending_pick_fallback_rank1 slug=%s reason=no_match",
            entry.repo_slug,
        )
    pick_scene = scenes[-1]
    logger.info(
        "episode.trending_pick slug=%s rank=%s",
        entry.repo_slug, entry.rank,
    )
    return entry, pick_scene
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_episode_pipeline_trending_pick.py
cd showrunner && uv run pytest -q
```

Expected: 3 tests pass; full suite 728 passed (725 + 3 new).

- [ ] **Step 5: Report**

Report: modified `episode_pipeline.py` (added `produce_trending_pick` + `_pick_entry_from_scene`). Tests: +3 new.

---

## Task 10: autonomous_loop._EpisodeSource evolution (types only)

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_EpisodeSource` dataclass at line 210; new init state fields)

- [ ] **Step 1: Write the failing tests**

Add to `showrunner/tests/test_autonomous_loop_episode.py` (append):

```python
# ─── Plan §7+§8 Task 10: _EpisodeSource shape (types only) ─────────────

from showrunner.autonomous_loop import _EpisodeSource
from showrunner.episode_transitions import TransitionKind


def test_episode_source_has_transition_field_required() -> None:
    src = _EpisodeSource(
        transition=TransitionKind.DIRECT_ACK,
        url="https://github.com/owner/repo",
        submitter=None,
        chat_request_id=None,
        nav_scene=None,
    )
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.transition_scenes == ()
    assert src.collapsed_chat_request_ids == ()
    assert src.prior_summary is None
    assert src.bad_url is False


def test_episode_source_carries_callback_modifier_fields() -> None:
    from showrunner.show_ledger import EpisodeSummary
    from showrunner.episode_author import Scene

    prepended = (Scene(beat="callback", narration="ari we already did this.", cue_intents=()),)
    src = _EpisodeSource(
        transition=TransitionKind.GOOGLE_ACK,
        url="https://github.com/owner/repo",
        submitter="bryn",
        chat_request_id=42,
        nav_scene=None,
        transition_scenes=prepended,
        prior_summary=EpisodeSummary(repo="owner/repo", score=28, verdict_line="x"),
        collapsed_chat_request_ids=(11, 12),
    )
    assert src.transition_scenes == prepended
    assert src.collapsed_chat_request_ids == (11, 12)
    assert src.prior_summary.repo == "owner/repo"
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py::test_episode_source_has_transition_field_required tests/test_autonomous_loop_episode.py::test_episode_source_carries_callback_modifier_fields
```

Expected: TypeError — `_EpisodeSource` does not accept `transition`, `transition_scenes`, `prior_summary`, `collapsed_chat_request_ids` yet.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/autonomous_loop.py` near the existing `_EpisodeSource` dataclass (line 210), replace the entire dataclass with:

```python
@dataclass(frozen=True)
class _EpisodeSource:
    """Where the next episode's repo + transition-scenes come from.

    `transition` drives the mini-episode author choice. `url` may be empty
    pre-pick for TRENDING_BROWSE (the actual repo URL is filled in after
    produce_trending_pick runs). `transition_scenes` carries the mini-episode
    scenes the loop should queue BEFORE the roast. `collapsed_chat_request_ids`
    are the duplicate rows that were collapsed into a single CALLBACK scene;
    they get mark_skipped(reason="callback") on compile success.
    """

    transition: "TransitionKind"  # required — DIRECT_ACK / GOOGLE_ACK / TRENDING_BROWSE
    url: str                       # may be "" for TRENDING_BROWSE pre-pick
    submitter: str | None
    chat_request_id: int | None
    nav_scene: "ScenePlannerResult | None"
    transition_scenes: tuple["Scene", ...] = ()
    prior_summary: "EpisodeSummary | None" = None
    collapsed_chat_request_ids: tuple[int, ...] = ()
    bad_url: bool = False
```

Add the imports near the top of `autonomous_loop.py`:

```python
from .episode_author import Scene
from .episode_transitions import TransitionKind
from .trending_map import TrendingMap
```

In `__init__`, add the new state fields (place these alongside the existing episode-mode state around line 297):

```python
        # §7+§8 — cross-episode loop closure
        self._pending_trending_map: "TrendingMap | None" = None
        self._trending_preflight_task: asyncio.Task | None = None
        self._callback_enabled: bool = True
        self._autonomous_trending_on_empty: bool = True
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py
cd showrunner && uv run pytest -q
```

Expected: the two new shape tests pass. Existing `_EpisodeSource(...)` constructors at lines 1107 and 1116 will now fail because they don't pass `transition=`. That's expected — Task 11 fixes the call sites. For this task only, you may have RED tests at the call-site lines; the next task makes them green again.

If keeping the full suite green between tasks is important: temporarily make `transition` a keyword arg with a default of `TransitionKind.DIRECT_ACK` and fix call sites in Task 11. That keeps Task 10 green-on-completion. **Recommended:** keep `transition` required and accept that 2-3 existing tests will RED until Task 11.

- [ ] **Step 5: Report**

Report: modified `autonomous_loop.py` (`_EpisodeSource` dataclass, new init state). Tests: +2 new. Note which existing tests are temporarily RED awaiting Task 11; expected count failing.

---

## Task 11: autonomous_loop._select_next_episode_source — Phase A/B + callback collapse

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_select_next_episode_source` rewrite)
- Modify: `showrunner/showrunner/chat_request_queue.py` (add `peek_at(offset: int)` if not present)
- Create: `showrunner/tests/test_callback_collapse.py`

- [ ] **Step 1: Write the failing tests**

Create `showrunner/tests/test_callback_collapse.py`:

```python
"""Plan §7+§8 Task 11: Phase A walks chat queue marking duplicates;
Phase B assembles the source with the callback scene prepended (if any).
"""

from dataclasses import dataclass

import pytest

from showrunner.autonomous_loop import AutonomousLoop, _EpisodeSource
from showrunner.episode_author import Scene
from showrunner.episode_transitions import TransitionKind
from showrunner.show_ledger import EpisodeSummary, ShowLedger


@dataclass
class _FakeChatRow:
    id: int
    twitch_user: str
    github_repo: str
    github_url: str
    ack_text: str = "ack"
    ack_source: str = "template"


class _FakeChatQueue:
    def __init__(self, rows: list[_FakeChatRow]):
        self._rows = list(rows)
        self.skipped: list[tuple[int, str]] = []

    def peek_head(self):
        return self._rows[0] if self._rows else None

    def peek_at(self, offset: int):
        return self._rows[offset] if 0 <= offset < len(self._rows) else None

    def mark_skipped(self, row_id: int, reason: str) -> None:
        self.skipped.append((row_id, reason))


def _loop_with(queue: _FakeChatQueue, ledger: ShowLedger | None = None) -> AutonomousLoop:
    """Construct a loop bare enough for selector tests — skip __init__."""
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._chat_queue = queue
    loop._show_ledger = ledger or ShowLedger()
    loop._episode_seeded = True       # past seed bootstrap
    loop._config = type("Cfg", (), {"episode_seed_url": "", "episode_mode": True})()
    loop._autonomous_trending_on_empty = True
    loop._callback_enabled = True
    return loop


def test_phase_a_returns_google_ack_for_fresh_head() -> None:
    q = _FakeChatQueue([_FakeChatRow(1, "alex", "vercel/next.js", "https://github.com/vercel/next.js")])
    loop = _loop_with(q)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/vercel/next.js"
    assert src.submitter == "alex"
    assert src.collapsed_chat_request_ids == ()


def test_phase_a_returns_direct_ack_for_bad_url() -> None:
    q = _FakeChatQueue([
        _FakeChatRow(1, "alex", "nope/dead", "https://github.com/nope/dead", ack_source="template_bad_url"),
    ])
    loop = _loop_with(q)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.bad_url is True


def test_phase_a_walks_past_one_dup_collapses_callback() -> None:
    """row0 = duplicate, row1 = fresh → callback prepended onto GOOGLE_ACK."""
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="vercel/next.js", score=28, verdict_line="x"))
    q = _FakeChatQueue([
        _FakeChatRow(11, "ari", "vercel/next.js", "https://github.com/vercel/next.js"),
        _FakeChatRow(22, "clay", "astral-sh/ruff", "https://github.com/astral-sh/ruff"),
    ])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.GOOGLE_ACK
    assert src.url == "https://github.com/astral-sh/ruff"
    assert src.submitter == "clay"
    assert src.collapsed_chat_request_ids == (11,)
    # CALLBACK scene was authored & prepended (stub-author writes a 1-scene tuple).
    assert len(src.transition_scenes) >= 1


def test_phase_a_collapses_up_to_three_dups_then_takes_fresh() -> None:
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="a/one", score=10, verdict_line="x"))
    ledger.record(EpisodeSummary(repo="b/two", score=10, verdict_line="x"))
    ledger.record(EpisodeSummary(repo="c/three", score=10, verdict_line="x"))
    q = _FakeChatQueue([
        _FakeChatRow(1, "u1", "a/one", "https://github.com/a/one"),
        _FakeChatRow(2, "u2", "b/two", "https://github.com/b/two"),
        _FakeChatRow(3, "u3", "c/three", "https://github.com/c/three"),
        _FakeChatRow(4, "u4", "d/four", "https://github.com/d/four"),
    ])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.url == "https://github.com/d/four"
    assert src.collapsed_chat_request_ids == (1, 2, 3)


def test_phase_b_falls_to_trending_when_all_chat_rows_are_dups() -> None:
    ledger = ShowLedger()
    ledger.record(EpisodeSummary(repo="a/one", score=10, verdict_line="x"))
    q = _FakeChatQueue([_FakeChatRow(1, "u1", "a/one", "https://github.com/a/one")])
    loop = _loop_with(q, ledger=ledger)
    src = loop._select_next_episode_source()
    assert src is not None
    # Phase A found no fresh row; Phase B falls through to trending.
    assert src.transition is TransitionKind.TRENDING_BROWSE
    # Callback row was still consumed and the scene prepended.
    assert src.collapsed_chat_request_ids == (1,)
    assert len(src.transition_scenes) >= 1


def test_phase_b_returns_none_when_no_sources_no_trending() -> None:
    q = _FakeChatQueue([])
    loop = _loop_with(q)
    loop._autonomous_trending_on_empty = False
    src = loop._select_next_episode_source()
    assert src is None


def test_phase_b_returns_seed_direct_ack_first_time() -> None:
    q = _FakeChatQueue([])
    loop = _loop_with(q)
    loop._episode_seeded = False
    loop._config = type("Cfg", (), {
        "episode_seed_url": "https://github.com/astral-sh/ruff",
        "episode_mode": True,
    })()
    src = loop._select_next_episode_source()
    assert src is not None
    assert src.transition is TransitionKind.DIRECT_ACK
    assert src.url == "https://github.com/astral-sh/ruff"
    assert src.submitter is None
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_callback_collapse.py
```

Expected: the tests reach `_select_next_episode_source` but its current 2-branch implementation doesn't produce `TransitionKind` or collapsed scenes → multiple AttributeError / AssertionError.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/autonomous_loop.py`, locate the existing `_select_next_episode_source` (line 1083) and REPLACE it with:

```python
    def _select_next_episode_source(self) -> "_EpisodeSource | None":
        """Phase A: walk chat queue identifying duplicates (no state mutation).
        Phase B: assemble final source, prepending CALLBACK scene if any
        duplicates were collapsed. mark_skipped fires later (during compile
        success) so a failed compile leaves rows pending."""
        from .episode_transitions import TransitionContext, TransitionKind, author_transition  # local: avoid cycle at import-time

        # ── Phase A: chat walk ───────────────────────────────────────────
        primary: "_EpisodeSource | None" = None
        collapsed_ids: list[int] = []
        collapsed_submitters: list[str] = []
        ledger_slugs = self._show_ledger.recent_slugs() if self._show_ledger else frozenset()

        if self._chat_queue is not None:
            offset = 0
            while True:
                try:
                    head = self._chat_queue.peek_at(offset)
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "autonomous_loop.episode_chat_peek_failed offset=%s error=%s",
                        offset, str(e)[:160],
                    )
                    head = None
                if head is None:
                    break

                if head.ack_source == "template_bad_url":
                    primary = _EpisodeSource(
                        transition=TransitionKind.DIRECT_ACK,
                        url="",
                        submitter=head.twitch_user,
                        chat_request_id=head.id,
                        nav_scene=None,
                        bad_url=True,
                    )
                    break

                slug = _repo_slug_from_url(head.github_url)
                if self._callback_enabled and slug in ledger_slugs:
                    collapsed_ids.append(head.id)
                    collapsed_submitters.append(head.twitch_user)
                    offset += 1
                    continue

                # Fresh row → GOOGLE_ACK is the default chat transition.
                primary = _EpisodeSource(
                    transition=TransitionKind.GOOGLE_ACK,
                    url=head.github_url,
                    submitter=head.twitch_user,
                    chat_request_id=head.id,
                    nav_scene=None,
                )
                break

        # ── Phase B: assemble ────────────────────────────────────────────
        if primary is None:
            if not self._episode_seeded and getattr(self._config, "episode_seed_url", ""):
                primary = _EpisodeSource(
                    transition=TransitionKind.DIRECT_ACK,
                    url=self._config.episode_seed_url,
                    submitter=None,
                    chat_request_id=None,
                    nav_scene=None,
                )
            elif self._autonomous_trending_on_empty:
                primary = _EpisodeSource(
                    transition=TransitionKind.TRENDING_BROWSE,
                    url="",  # filled after produce_trending_pick
                    submitter=None,
                    chat_request_id=None,
                    nav_scene=None,
                )
            else:
                return None  # reactive fallback

        if collapsed_ids and primary is not None:
            # Build ONE callback scene naming up to 3 submitters.
            ctx = TransitionContext(
                kind=TransitionKind.CALLBACK,
                submitter=collapsed_submitters[0] if collapsed_submitters else None,
                target_repo_slug=None,
                target_repo_url=None,
                prior_summary=None,
                collapsed_submitters=tuple(collapsed_submitters[:3]),
                trending_map=None,
                memory=self._show_ledger.render() if self._show_ledger else "",
            )
            # author_transition is async; the selector runs in sync context.
            # We schedule it on the loop's running event loop and block.
            import asyncio
            callback_scenes: tuple[Scene, ...]
            try:
                callback_scenes = asyncio.get_event_loop().run_until_complete(
                    author_transition(self._planner, ctx)
                )
            except RuntimeError:
                # Already inside a running loop — caller is async. Use a sync
                # template-only path to avoid nested-loop issues.
                callback_scenes = (Scene(
                    beat="callback",
                    narration=f"{', '.join(collapsed_submitters[:3])} — we already did "
                              f"those. Score stands. Moving on.",
                    cue_intents=(),
                ),)

            primary = _EpisodeSource(
                transition=primary.transition,
                url=primary.url,
                submitter=primary.submitter,
                chat_request_id=primary.chat_request_id,
                nav_scene=primary.nav_scene,
                transition_scenes=tuple(callback_scenes) + primary.transition_scenes,
                prior_summary=primary.prior_summary,
                collapsed_chat_request_ids=tuple(collapsed_ids),
                bad_url=primary.bad_url,
            )

        return primary
```

> **Implementer note:** `_select_next_episode_source` is sync in the current code. The async `author_transition` call above breaks that. The cleanest fix is to make the selector async. If you make that change, also update its 2 call sites (`_compile_next_episode` and `_compile_next_episode_streaming`) to `await self._select_next_episode_source()`. The tests above call it synchronously via `__new__`-constructed loop — they will need `pytest.mark.asyncio` and `await` if you go async. **Recommendation:** make it async. Update the tests to be async functions and await the selector.

Also ensure `_chat_queue` exposes `peek_at(offset)`. In `showrunner/showrunner/chat_request_queue.py`, if `peek_at` doesn't already exist, add:

```python
    def peek_at(self, offset: int):
        """Look at the pending row at `offset` positions from the head (0-based).
        Returns None if no such row exists. Does NOT mutate state."""
        try:
            rows = self._fetch_pending_rows(limit=offset + 1)
        except Exception:  # noqa: BLE001
            return None
        if 0 <= offset < len(rows):
            return rows[offset]
        return None
```

(Replace `_fetch_pending_rows` with whatever the existing internal-list-getter is named in that file. Read the file to find the right helper.)

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_callback_collapse.py
cd showrunner && uv run pytest -q
```

Expected: 7 callback tests pass; full suite goes back to green (previously-RED `_EpisodeSource` call-site tests from Task 10 are now updated by this task's selector rewrite).

If existing `test_autonomous_loop_episode.py` callers still construct `_EpisodeSource` without `transition=`, update them with `transition=TransitionKind.DIRECT_ACK` (or whichever was implied by the old test).

- [ ] **Step 5: Report**

Report: rewrote `_select_next_episode_source` (sync → async if you took that path); modified `chat_request_queue.py` (added `peek_at`); updated existing `test_autonomous_loop_episode.py` fixtures to pass `transition=`. Tests: +7 new, total green.

---

## Task 12: trending preflight task (eager, single-flight)

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_maybe_kick_trending_preflight` + `_preflight_trending`)
- Modify: `showrunner/tests/test_autonomous_loop_episode.py` (new preflight cases)

- [ ] **Step 1: Write the failing tests**

Append to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
# ─── Plan §7+§8 Task 12: trending preflight ────────────────────────────

import asyncio
from unittest.mock import AsyncMock

from showrunner.autonomous_loop import AutonomousLoop
from showrunner.trending_map import TrendingEntry, TrendingMap


def _preflight_loop(*, chat_empty: bool = True, seeded: bool = True,
                    autonomous: bool = True, has_preflight_executor: bool = True):
    loop = AutonomousLoop.__new__(AutonomousLoop)
    class _Q:
        def peek_head(self): return None if chat_empty else "any"
        def peek_at(self, _o): return self.peek_head() if _o == 0 else None
    loop._chat_queue = _Q()
    loop._show_ledger = type("L", (), {"recent_slugs": lambda self, n=None: frozenset()})()
    loop._episode_seeded = seeded
    loop._autonomous_trending_on_empty = autonomous
    loop._pending_trending_map = None
    loop._trending_preflight_task = None
    loop._preflight_executor = "exec" if has_preflight_executor else None
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_fires_when_all_conditions_met(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()
    captured = {"called": False}

    async def fake_preflight():
        captured["called"] = True
        return TrendingMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    # Task should have been created.
    assert loop._trending_preflight_task is not None
    await loop._trending_preflight_task
    assert captured["called"] is True


def test_maybe_kick_trending_preflight_skips_when_chat_nonempty() -> None:
    loop = _preflight_loop(chat_empty=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_not_seeded() -> None:
    loop = _preflight_loop(seeded=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_disabled() -> None:
    loop = _preflight_loop(autonomous=False)
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


def test_maybe_kick_trending_preflight_skips_when_already_cached() -> None:
    loop = _preflight_loop()
    loop._pending_trending_map = TrendingMap(entries=(), period="today")
    loop._maybe_kick_trending_preflight()
    assert loop._trending_preflight_task is None


@pytest.mark.asyncio
async def test_maybe_kick_trending_preflight_is_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _preflight_loop()

    started = asyncio.Event()
    release = asyncio.Event()
    call_count = {"n": 0}

    async def fake_preflight():
        call_count["n"] += 1
        started.set()
        await release.wait()
        return TrendingMap(entries=(), period="today")

    monkeypatch.setattr(loop, "_preflight_trending", fake_preflight, raising=False)

    loop._maybe_kick_trending_preflight()
    await started.wait()
    # Kick again while the first task is still running — must be a no-op.
    loop._maybe_kick_trending_preflight()
    release.set()
    await loop._trending_preflight_task
    assert call_count["n"] == 1


@pytest.mark.asyncio
async def test_preflight_trending_filters_against_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """The preflight task filters trending entries against ShowLedger.recent_slugs."""
    loop = _preflight_loop()
    # Inject ledger with "a/one" already roasted.
    loop._show_ledger = type("L", (), {
        "recent_slugs": lambda self, n=None: frozenset({"a/one"}),
        "render": lambda self, n=4: "",
    })()

    raw_map = TrendingMap(
        entries=(
            TrendingEntry(repo_slug="a/one", repo_url="x", headline_text="x", description="d",
                          selector="s", rank=1, language="Py"),
            TrendingEntry(repo_slug="b/two", repo_url="x", headline_text="x", description="d",
                          selector="s", rank=2, language="Py"),
        ),
        period="today",
    )

    from showrunner.episode_capture import TrendingBundle
    from showrunner.browser_director import PageSnapshot

    snap = PageSnapshot(
        url="https://github.com/trending", title="t",
        visible_text="", viewport_text="", viewport_elements=(),
        scroll_state={"scrollY": 0, "scrollHeight": 1, "innerHeight": 1},
        visible_buttons=(), repo_map=None, trending_map=raw_map,
    )
    bundle = TrendingBundle(trending_url="https://github.com/trending", snapshot=snap, map=raw_map)

    async def fake_capture(executor):
        return bundle

    monkeypatch.setattr("showrunner.autonomous_loop.capture_trending", fake_capture, raising=False)

    result = await loop._preflight_trending()
    assert [e.repo_slug for e in result.entries] == ["b/two"]
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k preflight
```

Expected: `AttributeError: '_maybe_kick_trending_preflight'` and `'_preflight_trending'` don't exist on AutonomousLoop yet.

- [ ] **Step 3: Implement**

In `showrunner/showrunner/autonomous_loop.py`, add the two methods (anywhere in the class body — adjacent to `_compile_next_episode_streaming` is fine):

```python
    def _maybe_kick_trending_preflight(self) -> None:
        """Fire the hidden-executor trending capture *eagerly* if conditions hold.

        Fires when ALL true:
          - _autonomous_trending_on_empty is True
          - _pending_trending_map is None (no cached map)
          - _trending_preflight_task is None or .done() (no in-flight task)
          - chat_queue head is None (no chat to interrupt)
          - _episode_seeded is True (past seed bootstrap)
          - _preflight_executor is not None (hidden executor configured)
        """
        if not self._autonomous_trending_on_empty:
            return
        if self._pending_trending_map is not None:
            return
        if self._trending_preflight_task is not None and not self._trending_preflight_task.done():
            return
        if getattr(self, "_preflight_executor", None) is None:
            return
        try:
            head = self._chat_queue.peek_head() if self._chat_queue else None
        except Exception:  # noqa: BLE001
            head = None
        if head is not None:
            return
        if not self._episode_seeded:
            return

        async def _runner():
            try:
                self._pending_trending_map = await self._preflight_trending()
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "episode.trending_preflight_failed error=%s",
                    str(e)[:160],
                )
                self._pending_trending_map = None

        self._trending_preflight_task = asyncio.create_task(_runner())

    async def _preflight_trending(self) -> "TrendingMap":
        """Navigate the hidden executor to /trending and return a filtered map."""
        from .episode_capture import capture_trending
        from .trending_map import TrendingMap

        started = self._clock()
        logger.info("episode.trending_preflight_start period=today")
        bundle = await capture_trending(self._preflight_executor)
        raw_map = bundle.map
        ledger_slugs = self._show_ledger.recent_slugs() if self._show_ledger else frozenset()
        filtered = raw_map.filter_against(ledger_slugs).filter_low_signal()
        elapsed = self._clock() - started
        logger.info(
            "episode.trending_preflight_done total_entries=%s filtered_entries=%s elapsed_sec=%.2f",
            len(raw_map.entries), len(filtered.entries), elapsed,
        )
        return filtered
```

Add at the top of the file (with the other showrunner imports):

```python
from .episode_capture import capture_trending
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k preflight
cd showrunner && uv run pytest -q
```

Expected: 7 new preflight tests pass; full suite green.

- [ ] **Step 5: Report**

Report: modified `autonomous_loop.py` (added `_maybe_kick_trending_preflight`, `_preflight_trending`). Tests: +7 new.

---

## Task 13: autonomous_loop._maybe_kick_compile_ahead (pusher-side trigger)

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_maybe_kick_compile_ahead` + call site in `_pusher_worker`)
- Modify: `showrunner/tests/test_autonomous_loop_episode.py` (compile-ahead cases)

- [ ] **Step 1: Write the failing tests**

Append to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
# ─── Plan §7+§8 Task 13: compile-ahead trigger ─────────────────────────

import time

from showrunner.autonomous_loop import AutonomousLoop


def _compile_ahead_loop():
    loop = AutonomousLoop.__new__(AutonomousLoop)
    loop._episode_stream_complete = True
    loop._episode_scenes = __import__("collections").deque()
    loop._episode_stream_task = None
    loop._episode_producer_stream = AsyncMock()  # truthy
    loop._episode_producer = None
    return loop


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_fires_at_low_runway(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    called = {"n": 0}

    async def fake_compile():
        called["n"] += 1

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is not None or called["n"] >= 0
    # wait for the fire-and-forget task to actually run
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert called["n"] == 1


def test_maybe_kick_compile_ahead_no_fire_above_runway_threshold() -> None:
    loop = _compile_ahead_loop()
    loop._maybe_kick_compile_ahead(runway_sec=60.0)
    assert loop._episode_stream_task is None


def test_maybe_kick_compile_ahead_no_fire_if_scenes_pending() -> None:
    loop = _compile_ahead_loop()
    loop._episode_scenes.append("any-segment")
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is None


def test_maybe_kick_compile_ahead_no_fire_if_stream_in_flight() -> None:
    loop = _compile_ahead_loop()
    loop._episode_stream_complete = False
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    assert loop._episode_stream_task is None


@pytest.mark.asyncio
async def test_maybe_kick_compile_ahead_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = _compile_ahead_loop()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def fake_compile():
        calls["n"] += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(loop, "_compile_next_episode_streaming", fake_compile, raising=False)
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    await started.wait()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    release.set()
    await loop._episode_stream_task
    assert calls["n"] == 1


def test_maybe_kick_compile_ahead_returns_within_10ms() -> None:
    loop = _compile_ahead_loop()
    t0 = time.monotonic()
    loop._maybe_kick_compile_ahead(runway_sec=30.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.01, f"expected fire-and-forget under 10ms, got {elapsed*1000:.2f}ms"
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k compile_ahead
```

Expected: `AttributeError: _maybe_kick_compile_ahead`.

- [ ] **Step 3: Implement**

Add to `AutonomousLoop`:

```python
    def _maybe_kick_compile_ahead(self, *, runway_sec: float) -> None:
        """Fire-and-forget: schedule the next compile when runway is draining
        AND the current episode is finished streaming AND the deque is empty.

        Idempotent — guarded by the existing in-flight check inside
        _compile_next_episode_streaming."""
        if runway_sec >= 45.0:
            return
        if not self._episode_stream_complete:
            return
        if len(self._episode_scenes) > 0:
            return
        if self._episode_producer_stream is None and self._episode_producer is None:
            return
        if self._episode_stream_task is not None and not self._episode_stream_task.done():
            return
        logger.info("autonomous_loop.compile_ahead_kicked runway_sec=%.2f", runway_sec)
        self._episode_stream_task = asyncio.create_task(self._compile_next_episode_streaming())
```

In `_pusher_worker`, after each push completes (locate the existing "scene pushed" logging — likely near line 755), add:

```python
                # §7+§8 — fire compile-ahead and trending preflight while audio plays.
                if self._config.episode_mode:
                    try:
                        self._maybe_kick_compile_ahead(runway_sec=push.runway_sec)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("autonomous_loop.compile_ahead_kick_failed error=%s", str(e)[:160])
                    try:
                        self._maybe_kick_trending_preflight()
                    except Exception as e:  # noqa: BLE001
                        logger.warning("autonomous_loop.trending_preflight_kick_failed error=%s", str(e)[:160])
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k compile_ahead
cd showrunner && uv run pytest -q
```

Expected: 6 new compile-ahead tests pass; full suite green.

- [ ] **Step 5: Report**

Report: modified `autonomous_loop.py` (added `_maybe_kick_compile_ahead`, wired into `_pusher_worker`). Tests: +6 new.

---

## Task 14: autonomous_loop._compile_next_episode_streaming dispatch by transition

**Files:**
- Modify: `showrunner/showrunner/autonomous_loop.py` (`_compile_next_episode_streaming` body)
- Modify: `showrunner/tests/test_autonomous_loop_episode.py` (transition-dispatch cases)

- [ ] **Step 1: Write the failing tests**

Append to `showrunner/tests/test_autonomous_loop_episode.py`:

```python
# ─── Plan §7+§8 Task 14: streaming compile dispatch by TransitionKind ──

@pytest.mark.asyncio
async def test_streaming_compile_queues_transition_scenes_before_roast(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a chat GOOGLE_ACK source with no collapsed callbacks, the deque
    must contain [google_ack_scene, roast_scene_1, roast_scene_2, ...] in order."""
    loop = _streaming_loop()  # existing helper in this file from prior tasks
    google_scene = Scene(beat="ack", narration="alex dropped next.js.", cue_intents=())

    async def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/vercel/next.js",
            submitter="alex",
            chat_request_id=42,
            nav_scene=None,
            transition_scenes=(google_scene,),
        )

    async def fake_producer(url, *, memory=""):
        from showrunner.segment_plan import SegmentPlan
        yield SegmentPlan(title="scene_1", narration="claim.", cues=(), source="episode")
        yield SegmentPlan(title="scene_2", narration="install.", cues=(), source="episode")
        from showrunner.episode_author import Verdict
        yield Verdict(score=28, line="28/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    titles = [s.title if hasattr(s, "title") else s.beat for s in list(loop._episode_scenes)]
    assert titles[0] == "ack"
    assert titles[1:] == ["scene_1", "scene_2"]


@pytest.mark.asyncio
async def test_streaming_compile_callback_rows_get_mark_skipped_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a CALLBACK was prepended (collapsed_chat_request_ids set),
    mark_skipped(reason='callback') fires for each ID after the stream
    yields its first scene (proof the compile succeeded)."""
    skipped: list[tuple[int, str]] = []

    class _Q:
        def mark_skipped(self, row_id: int, reason: str) -> None:
            skipped.append((row_id, reason))
        def mark_fired(self, row_id: int) -> None: ...
        def peek_head(self): return None
        def peek_at(self, _o): return None

    loop = _streaming_loop()
    loop._chat_queue = _Q()
    cb_scene = Scene(beat="callback", narration="ari already did this.", cue_intents=())
    google_scene = Scene(beat="ack", narration="bryn dropped...", cue_intents=())

    async def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.GOOGLE_ACK,
            url="https://github.com/x/y",
            submitter="bryn",
            chat_request_id=99,
            nav_scene=None,
            transition_scenes=(cb_scene, google_scene),
            collapsed_chat_request_ids=(11, 12),
        )

    async def fake_producer(url, *, memory=""):
        from showrunner.segment_plan import SegmentPlan
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        from showrunner.episode_author import Verdict
        yield Verdict(score=10, line="10/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer

    await loop._compile_next_episode_streaming()
    assert (11, "callback") in skipped
    assert (12, "callback") in skipped


@pytest.mark.asyncio
async def test_streaming_compile_trending_branch_uses_cached_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """TRENDING_BROWSE consults _pending_trending_map; calls produce_trending_pick
    to get (entry, pick_scene); then streams roast for entry.repo_url."""
    loop = _streaming_loop()
    tm = TrendingMap(
        entries=(TrendingEntry(
            repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
            headline_text="kuzu-db / kuzu", description="Graph",
            selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++",
        ),),
        period="today",
    )
    loop._pending_trending_map = tm

    async def fake_select():
        return _EpisodeSource(
            transition=TransitionKind.TRENDING_BROWSE,
            url="",
            submitter=None,
            chat_request_id=None,
            nav_scene=None,
        )

    pick_scene = Scene(beat="pick", narration="kuzu-db.", cue_intents=())
    browse_scene = Scene(beat="browse", narration="chat is quiet.", cue_intents=())

    async def fake_pick(executor, client, memory):
        return tm.entries[0], pick_scene

    async def fake_producer(url, *, memory=""):
        assert url == "https://github.com/kuzu-db/kuzu"
        from showrunner.segment_plan import SegmentPlan
        yield SegmentPlan(title="s1", narration="x", cues=(), source="episode")
        from showrunner.episode_author import Verdict
        yield Verdict(score=50, line="50/100.")

    loop._select_next_episode_source = fake_select  # type: ignore[assignment]
    loop._episode_producer_stream = fake_producer
    monkeypatch.setattr("showrunner.autonomous_loop.produce_trending_pick", fake_pick, raising=False)
    # Author the browse scene via author_transition stub:
    async def fake_author_transition(client, ctx):
        return (browse_scene,)
    monkeypatch.setattr("showrunner.autonomous_loop.author_transition", fake_author_transition, raising=False)

    await loop._compile_next_episode_streaming()
    titles = [s.title if hasattr(s, "title") else s.beat for s in list(loop._episode_scenes)]
    assert "browse" in titles
    assert "pick" in titles
    # After consumption, the cache is cleared.
    assert loop._pending_trending_map is None
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k streaming_compile
```

Expected: failures — current `_compile_next_episode_streaming` doesn't consume `transition_scenes`, doesn't dispatch by `TransitionKind`, doesn't call `produce_trending_pick`.

- [ ] **Step 3: Implement**

Modify `_compile_next_episode_streaming` ([autonomous_loop.py:1244](showrunner/showrunner/autonomous_loop.py#L1244)). Replace the existing source-handling and stream-spawn logic with this dispatch (keep the existing instrumentation/logging where reasonable):

```python
    async def _compile_next_episode_streaming(self) -> None:
        if self._episode_stream_task is not None and not self._episode_stream_task.done():
            return
        source = await self._select_next_episode_source() if asyncio.iscoroutinefunction(
            self._select_next_episode_source
        ) else self._select_next_episode_source()
        if source is None:
            return

        # ── DIRECT_ACK (bad URL) ────────────────────────────────────────
        if source.transition is TransitionKind.DIRECT_ACK and source.bad_url:
            for s in source.transition_scenes:
                self._episode_scenes.append(_scene_to_segment(s, source.url))
            self._episode_repo_url = ""
            self._mark_collapsed_callbacks_skipped(source)
            if source.chat_request_id is not None and self._chat_queue is not None:
                try:
                    self._chat_queue.mark_skipped(source.chat_request_id, "bad_url")
                except Exception as e:  # noqa: BLE001
                    logger.warning("autonomous_loop.episode_mark_skipped_failed error=%s", str(e)[:160])
            return

        # ── TRENDING_BROWSE: resolve URL via cached map ─────────────────
        if source.transition is TransitionKind.TRENDING_BROWSE:
            from .episode_pipeline import produce_trending_pick
            from .episode_transitions import TransitionContext, author_transition

            tm = self._pending_trending_map
            self._pending_trending_map = None  # consume one-shot cache
            if tm is None or not tm.entries:
                logger.info("autonomous_loop.trending_branch_no_map — falling back to reactive")
                return

            # Author the browse scene first (1-scene chat-is-quiet beat).
            browse_ctx = TransitionContext(
                kind=TransitionKind.TRENDING_BROWSE,
                submitter=None, target_repo_slug=None, target_repo_url=None,
                prior_summary=None, collapsed_submitters=(),
                trending_map=tm, memory=self._show_ledger.render() if self._show_ledger else "",
            )
            browse_scenes = await author_transition(self._planner, browse_ctx)
            # produce_trending_pick captures and authors the pick scene.
            pick_result = await produce_trending_pick(
                self._preflight_executor, self._planner,
                memory=self._show_ledger.render() if self._show_ledger else "",
            )
            if pick_result is None:
                logger.info("autonomous_loop.trending_pick_failed — reactive fallback")
                return
            entry, pick_scene = pick_result

            # Queue: prepended callbacks + browse + pick, then stream roast for the picked URL.
            for s in source.transition_scenes:
                self._episode_scenes.append(_scene_to_segment(s, ""))
            for s in browse_scenes:
                self._episode_scenes.append(_scene_to_segment(s, "https://github.com/trending"))
            self._episode_scenes.append(_scene_to_segment(pick_scene, entry.repo_url))
            self._episode_repo_url = entry.repo_url
            await self._stream_roast(entry.repo_url, submitter=None, chat_request_id=None,
                                     collapsed_callback_ids=source.collapsed_chat_request_ids)
            return

        # ── DIRECT_ACK (seed) / GOOGLE_ACK ──────────────────────────────
        # Queue transition_scenes (callback prepend + ack), then roast.
        for s in source.transition_scenes:
            self._episode_scenes.append(_scene_to_segment(s, source.url))
        self._episode_repo_url = source.url
        self._episode_submitter = source.submitter
        await self._stream_roast(
            source.url, submitter=source.submitter,
            chat_request_id=source.chat_request_id,
            collapsed_callback_ids=source.collapsed_chat_request_ids,
        )
```

Extract the existing stream-task body into a private helper `_stream_roast` so dispatch stays readable:

```python
    async def _stream_roast(
        self, repo_url: str, *,
        submitter: str | None,
        chat_request_id: int | None,
        collapsed_callback_ids: tuple[int, ...] = (),
    ) -> None:
        """Open the streaming producer for `repo_url`, append scenes to the
        deque as they arrive, record the EpisodeSummary on completion, and
        mark_skipped(reason='callback') for any collapsed callback rows."""
        # [Body of the existing _stream_runner — same logic; reuse what's there.
        #  At the END (in the `finally` block after _episode_stream_complete=True),
        #  add:
        if collapsed_callback_ids and self._chat_queue is not None:
            for row_id in collapsed_callback_ids:
                try:
                    self._chat_queue.mark_skipped(row_id, "callback")
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "autonomous_loop.callback_mark_skipped_failed id=%s error=%s",
                        row_id, str(e)[:160],
                    )
```

Add the helper used above:

```python
def _scene_to_segment(scene, fallback_url: str):
    """Wrap a Scene (no grounded cues) as a SegmentPlan for the deque.

    Transition scenes have cue_intents (not grounded cues). They go through
    the same per-scene grounding the roast does — but for prepended ack /
    callback scenes that lack page-changing cues, the grounder is a no-op
    (intents map to point/highlight if any, otherwise the narration just
    plays). For safety, we wrap to SegmentPlan with empty cues — operator
    can later add a grounder pass for transition scenes if needed."""
    from .segment_plan import SegmentPlan
    return SegmentPlan(
        title=scene.beat or "transition",
        narration=scene.narration,
        cues=(),  # transition scenes intentionally have no grounded browser cues
        source="transition",
    )


    def _mark_collapsed_callbacks_skipped(self, source) -> None:
        if not source.collapsed_chat_request_ids or self._chat_queue is None:
            return
        for row_id in source.collapsed_chat_request_ids:
            try:
                self._chat_queue.mark_skipped(row_id, "callback")
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "autonomous_loop.callback_mark_skipped_failed id=%s error=%s",
                    row_id, str(e)[:160],
                )
```

> **Implementer note:** the existing `_stream_runner` inside `_compile_next_episode_streaming` is ~150 lines. Extract it whole into `_stream_roast` rather than rewriting it. Add the `collapsed_callback_ids` handling at the end of its `finally` block. Keep all the existing telemetry (`episode_stream_first_scene`, etc.).

Imports near top:

```python
from .episode_pipeline import produce_trending_pick
from .episode_transitions import TransitionContext, author_transition
```

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_autonomous_loop_episode.py -k streaming_compile
cd showrunner && uv run pytest -q
```

Expected: 3 new dispatch tests pass; full suite green.

- [ ] **Step 5: Report**

Report: refactored `_compile_next_episode_streaming` into a dispatch + `_stream_roast` helper; added `_scene_to_segment`, `_mark_collapsed_callbacks_skipped`. Tests: +3 new.

---

## Task 15: tools/run_autonomous_loop.py — CLI flags + env vars + producer wiring

**Files:**
- Modify: `showrunner/tools/run_autonomous_loop.py` (new args; env wiring; pass to loop)
- Modify: `showrunner/tests/test_run_autonomous_loop_layout.py` (new arg-parsing tests)

- [ ] **Step 1: Write the failing tests**

Append to `showrunner/tests/test_run_autonomous_loop_layout.py`:

```python
# ─── Plan §7+§8 Task 15: new CLI flags + env vars ──────────────────────


def test_autonomous_trending_on_empty_default_off_without_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args([])
    # Without --episode-mode, the trending fallback defaults OFF.
    resolved = run_autonomous_loop._resolve_autonomous_trending_on_empty(args)
    assert resolved is False


def test_autonomous_trending_on_empty_default_on_with_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    resolved = run_autonomous_loop._resolve_autonomous_trending_on_empty(args)
    assert resolved is True


def test_autonomous_trending_on_empty_flag_overrides_default(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--autonomous-trending-on-empty=false",
    ])
    assert run_autonomous_loop._resolve_autonomous_trending_on_empty(args) is False


def test_autonomous_trending_on_empty_env_var(monkeypatch):
    monkeypatch.setenv("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY", "false")
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    assert run_autonomous_loop._resolve_autonomous_trending_on_empty(args) is False


def test_callback_on_duplicates_default_on_with_episode_mode(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_CALLBACK_ON_DUPLICATES", raising=False)
    args = run_autonomous_loop._parser().parse_args(["--episode-mode"])
    assert run_autonomous_loop._resolve_callback_on_duplicates(args) is True


def test_callback_on_duplicates_flag_overrides(monkeypatch):
    monkeypatch.delenv("SHOWRUNNER_CALLBACK_ON_DUPLICATES", raising=False)
    args = run_autonomous_loop._parser().parse_args([
        "--episode-mode", "--callback-on-duplicates=false",
    ])
    assert run_autonomous_loop._resolve_callback_on_duplicates(args) is False
```

- [ ] **Step 2: Run to confirm failure**

```
cd showrunner && uv run pytest -q tests/test_run_autonomous_loop_layout.py -k "trending_on_empty or callback_on_duplicates"
```

Expected: `AttributeError: _resolve_autonomous_trending_on_empty` / `_resolve_callback_on_duplicates`; or `unrecognized arguments`.

- [ ] **Step 3: Implement**

In `showrunner/tools/run_autonomous_loop.py`, locate the existing argparse setup. Add the two new flags (use `type=` lambdas to parse "true"/"false"/"1"/"0"):

```python
def _parse_bool(value: str) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(...)
    # ... existing flags ...
    parser.add_argument(
        "--autonomous-trending-on-empty",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=None,  # None means "use env or episode-mode default"
        help="When chat is empty + seed used, navigate to github.com/trending "
             "and pick a fresh repo. Default: ON when --episode-mode, OFF otherwise.",
    )
    parser.add_argument(
        "--callback-on-duplicates",
        type=_parse_bool,
        nargs="?",
        const=True,
        default=None,
        help="When a chat row submits a repo already in ShowLedger.recent(), "
             "collapse into a callback acknowledgement instead of re-roasting. "
             "Default: ON when --episode-mode, OFF otherwise.",
    )
    return parser


def _resolve_autonomous_trending_on_empty(args) -> bool:
    if args.autonomous_trending_on_empty is not None:
        return bool(args.autonomous_trending_on_empty)
    env = os.environ.get("SHOWRUNNER_AUTONOMOUS_TRENDING_ON_EMPTY")
    if env is not None:
        return _parse_bool(env)
    return bool(getattr(args, "episode_mode", False))


def _resolve_callback_on_duplicates(args) -> bool:
    if args.callback_on_duplicates is not None:
        return bool(args.callback_on_duplicates)
    env = os.environ.get("SHOWRUNNER_CALLBACK_ON_DUPLICATES")
    if env is not None:
        return _parse_bool(env)
    return bool(getattr(args, "episode_mode", False))
```

In the loop-construction section, pass the resolved values to the loop's state:

```python
loop = AutonomousLoop(...)
loop._autonomous_trending_on_empty = _resolve_autonomous_trending_on_empty(args)
loop._callback_enabled = _resolve_callback_on_duplicates(args)
```

(Or pass them as constructor kwargs — preferred — by adding `autonomous_trending_on_empty: bool = True` and `callback_enabled: bool = True` to `AutonomousLoop.__init__`. If you take the constructor route, also update Task 10's state-init list to read from the constructor.)

- [ ] **Step 4: Run to confirm pass + no regressions**

```
cd showrunner && uv run pytest -q tests/test_run_autonomous_loop_layout.py
cd showrunner && uv run pytest -q
```

Expected: 6 new flag tests pass; full suite green.

- [ ] **Step 5: Report**

Report: modified `tools/run_autonomous_loop.py` (added `_parse_bool`, `_resolve_*`, flag definitions; wired into loop construction). Tests: +6 new.

---

## Task 16: Live tests (opt-in `@pytest.mark.live`)

**Files:**
- Create: `showrunner/tests/live/__init__.py`
- Create: `showrunner/tests/live/test_trending_parse_live.py`
- Create: `showrunner/tests/live/test_anthropic_transitions_live.py`
- Create: `showrunner/tests/live/test_peek_link_live.py`
- Modify: `showrunner/pyproject.toml` (register `live` marker)

- [ ] **Step 1: Register the marker + create __init__**

Add to `showrunner/pyproject.toml` under `[tool.pytest.ini_options]` (or wherever pytest config lives):

```toml
[tool.pytest.ini_options]
markers = [
    "live: tests that hit real external services (network, Anthropic, Playwright). Opt-in.",
]
addopts = "-m 'not live'"
```

Create `showrunner/tests/live/__init__.py` as an empty file.

- [ ] **Step 2: Write the live trending parse test**

Create `showrunner/tests/live/test_trending_parse_live.py`:

```python
"""Live: navigate a real headless Chromium to github.com/trending and
assert _safe_trending_map returns ≥10 valid entries. Catches the day
GitHub redesigns the trending page.

Run: cd showrunner && uv run pytest -m live -q tests/live/test_trending_parse_live.py
"""

import pytest

pytestmark = pytest.mark.live


@pytest.mark.asyncio
async def test_real_trending_yields_ten_plus_entries() -> None:
    pytest.importorskip("playwright")
    from playwright.async_api import async_playwright

    from showrunner.browser_scout import _safe_trending_map, ScoutLimits

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto("https://github.com/trending", wait_until="domcontentloaded", timeout=10_000)
        tm = await _safe_trending_map(page, ScoutLimits())
        await browser.close()

    assert tm is not None, "trending_map must not be None on real /trending"
    assert len(tm.entries) >= 10, f"expected ≥10 entries, got {len(tm.entries)}"
    # All entries must have a slug shaped like owner/name.
    for e in tm.entries:
        assert "/" in e.repo_slug, f"bad slug: {e.repo_slug}"
        assert e.repo_url.startswith("https://github.com/"), e.repo_url
```

- [ ] **Step 3: Write the live Anthropic transitions test**

Create `showrunner/tests/live/test_anthropic_transitions_live.py`:

```python
"""Live: one real Anthropic call per TransitionKind. Asserts each returns
parseable Scenes. Gated on ANTHROPIC_API_KEY — skipped without it.

Cost: ~$0.10 total. Run: cd showrunner && uv run pytest -m live -q tests/live/test_anthropic_transitions_live.py
"""

import os

import pytest

from showrunner.episode_transitions import (
    TransitionContext,
    TransitionKind,
    author_transition,
)
from showrunner.show_ledger import EpisodeSummary
from showrunner.trending_map import TrendingEntry, TrendingMap

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.environ.get("ANTHROPIC_API_KEY"),
        reason="ANTHROPIC_API_KEY not set",
    ),
]


def _real_client():
    """Build the same SceneTextClient the production loop uses."""
    from showrunner.producer_client import SceneTextClient  # production class
    return SceneTextClient()  # uses env-default model


@pytest.mark.asyncio
async def test_direct_ack_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.DIRECT_ACK,
        submitter=None,
        target_repo_slug="astral-sh/ruff",
        target_repo_url="https://github.com/astral-sh/ruff",
        prior_summary=None, collapsed_submitters=(), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1
    assert scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_google_ack_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.GOOGLE_ACK,
        submitter="alex",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=None, collapsed_submitters=(), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1
    assert "alex" in scenes[0].narration.lower() or scenes[0].narration.strip() != ""


@pytest.mark.asyncio
async def test_callback_live_returns_at_least_one_scene() -> None:
    ctx = TransitionContext(
        kind=TransitionKind.CALLBACK,
        submitter="ari",
        target_repo_slug="vercel/next.js",
        target_repo_url="https://github.com/vercel/next.js",
        prior_summary=EpisodeSummary(
            repo="vercel/next.js", score=28, verdict_line="Investor theater. 28 out of 100.",
        ),
        collapsed_submitters=("ari",), trending_map=None, memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) >= 1


@pytest.mark.asyncio
async def test_trending_browse_live_returns_two_scenes() -> None:
    entries = (
        TrendingEntry(repo_slug="kuzu-db/kuzu", repo_url="https://github.com/kuzu-db/kuzu",
                      headline_text="kuzu-db / kuzu", description="Graph DB",
                      selector='css=a[href$="/kuzu-db/kuzu"]', rank=1, language="C++"),
        TrendingEntry(repo_slug="astral-sh/ruff", repo_url="https://github.com/astral-sh/ruff",
                      headline_text="astral-sh / ruff", description="Linter",
                      selector='css=a[href$="/astral-sh/ruff"]', rank=2, language="Rust"),
    )
    ctx = TransitionContext(
        kind=TransitionKind.TRENDING_BROWSE,
        submitter=None, target_repo_slug=None, target_repo_url=None,
        prior_summary=None, collapsed_submitters=(),
        trending_map=TrendingMap(entries=entries, period="today"),
        memory="",
    )
    scenes = await author_transition(_real_client(), ctx)
    assert len(scenes) == 2
```

- [ ] **Step 4: Write the live peek_link test**

Create `showrunner/tests/live/test_peek_link_live.py`:

```python
"""Live: peek_link against real static + SPA pages.

Run: cd showrunner && uv run pytest -m live -q tests/live/test_peek_link_live.py
"""

import pytest

from showrunner.link_peek import peek_link

pytestmark = pytest.mark.live


@pytest.mark.asyncio
async def test_peek_link_real_static_page_returns_title() -> None:
    peek = await peek_link("https://example.com/", timeout_sec=5.0)
    assert peek is not None, "example.com should return a parseable static page"
    assert peek.title != ""


@pytest.mark.asyncio
async def test_peek_link_real_404_returns_none() -> None:
    peek = await peek_link("https://example.com/this-should-be-404", timeout_sec=5.0)
    # example.com 404s land on a real 404 response.
    assert peek is None
```

- [ ] **Step 5: Run the live suite explicitly + confirm default suite still skips it**

```
cd showrunner && uv run pytest -q                                    # default — no live tests run
cd showrunner && uv run pytest -m live -q tests/live/                # live opt-in
```

Expected default: previous baseline + this plan's additions (no live tests counted). Expected live: ~7 tests pass (skip Anthropic ones if API key absent).

- [ ] **Step 6: Report**

Report: created 3 live test files + live __init__; modified pyproject.toml (markers, addopts). Tests: +0 to default suite (live tests skipped); manual live run validates.

---

## Task 17: Manual smoke checklist documentation

**Files:**
- Create: `showrunner/MANUAL_SMOKE_TRANSITIONS.md`

- [ ] **Step 1: Write the document**

Create `showrunner/MANUAL_SMOKE_TRANSITIONS.md`:

```markdown
# Manual Smoke — Episode Transitions & Autonomous Discovery

Run after the §7+§8 tasks are complete. Pre-req: unit suite green (`uv run pytest -q`), live suite green if API key available (`uv run pytest -m live -q`).

## A. Autonomous trending fallback

```bash
cd showrunner && ../activity_screen/.venv/bin/python -m tools.run_autonomous_loop \
   --headed --episode-mode --autonomous-trending-on-empty \
   --episode-seed-url https://github.com/astral-sh/ruff
```

Watch the live log for these events in order:

1. `episode.capture url=https://github.com/astral-sh/ruff` — seed episode begins
2. `autonomous_loop.episode_stream_first_scene` — first ruff scene ready
3. Avatar speaks; the ruff roast plays through (~5 scenes + verdict)
4. `autonomous_loop.compile_ahead_kicked runway_sec=<value below 45>` — fires DURING ruff audio
5. `episode.trending_preflight_start period=today`
6. `episode.trending_preflight_done total_entries=<≥15> filtered_entries=<≥10> elapsed_sec=<≤3.0>`
7. `episode.transition_authored kind=trending_browse status=ok scenes=2`
8. `episode.trending_pick slug=<owner/name> rank=<1..15>`
9. Visible browser navigates to `https://github.com/trending` while the avatar speaks
10. Cursor clicks the chosen card; URL changes to the picked repo
11. New repo's roast streams (`episode.stream_first_scene` ≤15s after the click)

Failure modes to confirm DO NOT happen:
- `session_clock.backward_jump_rejected` in showrunner.log
- HLS watchdog tier-3 reattach in the browser console
- Any `episode.trending_preflight_failed` (should only fire if /trending is broken)

## B. Chat queue with mixed fresh/duplicate rows

Pre-load the chat queue via the ingester with 3 rows (in order):

1. Row 1: a fresh repo (e.g. `caddyserver/caddy`)
2. Row 2: a repo identical to the seed (`astral-sh/ruff`) — should collapse to callback
3. Row 3: another fresh repo (e.g. `denoland/deno`)

Run:

```bash
cd showrunner && ../activity_screen/.venv/bin/python -m tools.run_autonomous_loop \
   --headed --episode-mode \
   --episode-seed-url https://github.com/astral-sh/ruff \
   --chat-queue-db /tmp/chat.sqlite
```

After the seed episode finishes (ruff), confirm:

1. `autonomous_loop.callback_collapsed count=1 repo_slugs=[astral-sh/ruff] submitters=[<u2>]`
2. The callback scene plays — avatar says something like "<u2>, we already did ruff. Score stands."
3. `episode.transition_authored kind=google_ack` for Row 3 (denoland/deno) — Row 2 was collapsed, Row 3 became the actual transition
4. The Google search motion plays: new tab opens, query is typed, first GitHub result is clicked
5. denoland/deno's roast streams

Failure modes:
- The avatar starting a roast of ruff a second time (callback collapse failed)
- A bare GOOGLE_ACK without the callback prepend (collapsed_chat_request_ids not threaded)
- `autonomous_loop.callback_mark_skipped_failed` for Row 2 (mark_skipped should succeed)

## C. Visit-link curiosity beat

Seed with a repo that has a homepage link (e.g. `tinygrad/tinygrad` — has `tinygrad.org`):

```bash
cd showrunner && ../activity_screen/.venv/bin/python -m tools.run_autonomous_loop \
   --headed --episode-mode \
   --episode-seed-url https://github.com/tinygrad/tinygrad
```

Confirm in the log:

1. `episode.link_peek_start url=https://tinygrad.org/` during capture
2. `episode.link_peek_done url=https://tinygrad.org/ status_code=200 chars=<N>`
3. The author MAY emit a `visit_link` cue intent — if it does:
4. `autonomous_loop.visit_link_grounded scene_id=<N> url=https://tinygrad.org/ op_pair=(click,back)` (or `(new_tab,close_tab)`)
5. Visible browser briefly opens tinygrad.org, then `back` returns to the repo before the next scene
6. The verdict still plays on the repo, not on the homepage

Failure modes:
- The avatar getting stuck on tinygrad.org (missing `back` cue)
- A `mailto:` or `javascript:` link being clicked (grounder rejection failed)

## D. After-action review

If any of the three scenarios fail, gather:

- Last 200 lines of `logs/live-run/showrunner.log`
- The browser console log (visible in DevTools when `?debug=1` is appended to the wrapper URL)
- The matching `episode.transition_authored` raw response from the M1 /debug mirror

Report verbatim in the task report — do NOT delete the log files.
```

- [ ] **Step 2: Run pytest as a sanity check**

```
cd showrunner && uv run pytest -q
```

No code changed in this task — just a doc — but confirm full suite still green.

- [ ] **Step 3: Report**

Report: created `MANUAL_SMOKE_TRANSITIONS.md`. No code change.

---

## Self-review summary (run by the implementer before requesting review)

Before reporting the plan as complete, re-skim the spec section by section:

1. **Compile-ahead trigger** — covered by Tasks 13 (the trigger itself) + 14 (the compile that runs after).
2. **Source selection (Phase A/B + callback collapse)** — covered by Tasks 10 (types) + 11 (logic).
3. **4 mini-episode authors** — covered by Task 8 (module + all 4 prompts) + Task 11 (CALLBACK invocation from selector) + Task 14 (DIRECT_ACK / GOOGLE_ACK / TRENDING_BROWSE invocations from compile dispatch).
4. **Trending preflight** — covered by Task 12.
5. **Trending pick** — covered by Tasks 2 (scout), 3 (capture), 9 (pipeline).
6. **Link curiosity** — covered by Tasks 4 (link_peek), 5 (capture attach), 6 (author CUE_INTENT_KINDS), 7 (grounder visit_link).
7. **CLI flags + env vars** — covered by Task 15.
8. **Telemetry** — every new flow's log lines are inlined in the implementations of Tasks 4, 7, 8, 9, 11, 12, 13, 14.
9. **Gates** — anti_repeat / length / late-anchor are already enforced by the existing director; transitions inherit because they produce Scenes the grounder + executor process the same way.
10. **Failure ladders** — encoded in `_template_scene` (Task 8), `produce_trending_pick`'s rank-1 fallback (Task 9), preflight failure log (Task 12), and `_maybe_kick_compile_ahead`'s preconditions (Task 13).
11. **Live tests** — Task 16.
12. **Manual smoke** — Task 17.
13. **Non-goals** — `verdict_store.sqlite` (Plan 7), per-card trending narration, hunt_scroll/skim_scroll — none of those have tasks, which is correct.

Type contracts at the top of this plan are the single source of truth for cross-task signatures. If a task's code mentions a type not in that table, that's a bug — fix the task to match the contract.

---

## Definition of done for the whole plan

- `cd showrunner && uv run pytest -q` shows the new baseline (≥720 tests) all green.
- `cd showrunner && uv run pytest -m live -q tests/live/` passes when `ANTHROPIC_API_KEY` is set (or skips gracefully when not).
- Manual smoke checklist (§A, §B, §C from Task 17) reproduces.
- No `git add` / `git commit` performed by the implementer. Operator owns commits.
- Episode mode default OFF unchanged. Reactive path byte-for-byte unchanged. `STATUS.md` baseline updated by the operator (not the implementer).
