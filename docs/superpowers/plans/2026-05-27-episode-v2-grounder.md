# Episode v2 — Plan 3: Grounder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.
>
> **OPERATOR STANDING RULE (overrides the skill's commit steps):** NO `git add`, NO `git commit` — including from subagents. Each task ends with a **report only**: changed files, `uv run pytest -q` result, and any uncertainty.

**Goal:** Deterministically turn an `EpisodePlan` (Plan 2) + an `EvidenceBundle` (Plan 1) into `list[SegmentPlan]` — real browser cues with verified, unique, live-resolving targets — using the **point-first, auto-scroll-to-center** model, so a scene tours its receipts top-to-bottom in one continuous flow. Also: make `point` self-scroll (executor), and fix the 3 stale director tests by refining the kept click-rejection rule.

**Architecture:** A new `episode_grounder.py` maps each `CueIntent` to a `SegmentCue` by preferring a **captured selector** from the bundle outline (`css=#id` / `css=a[href=…]`, unique by construction — the research's #1 reliability lever) and falling back to a **shortest-unique `text=` span** (ported `_shortest_unique_span`, overlapping-count, Landmine #3), degrading to the receipt's section heading, then skipping. `section` intents become `scroll_to_anchor(target=id, value=selector)` (Landmine #2). Cues fire in narration order (= page order, because the author narrates top-to-bottom); a light backward-jump log flags out-of-order targets without reordering. Each scene is validated with `compile_segment` (trim-to-cap + drop-stale-anchor re-validation) and the director's narration-safety net. The heavy v1 `CompiledChunk`/dependency-chain/`Episode` machinery is **dropped** — the grounder returns ordinary `SegmentPlan`s the reactive runtime already consumes.

**Tech Stack:** Python 3.12, `pytest` + `pytest-asyncio`. Tests run from `showrunner/` with `uv run pytest -q`.

**Depends on:** Plan 1 (`EvidenceBundle`, `OutlineEntry`) and Plan 2 (`EpisodePlan`, `Scene`, `CueIntent`). Episode mode stays OFF — nothing calls `ground_episode` in the live loop yet (Plan 4). Reactive path unchanged except the two deliberate edits below.

**This plan's two reactive-touching edits (both intended, both made safe by tests):**
- **Executor `point` self-scroll** behind a config flag defaulting OFF (reactive behavior unchanged unless the episode executor opts in).
- **Director click-rule refinement** — check the AUTHORED target, not the resolved one, so `element:N` clicks (the form the rule itself recommends) stop being wrongly rejected. This fixes the 3 known-failing tests AND keeps the rule's real purpose (reject literal `click text=README.md`).

---

## File Structure

- **Modify** `showrunner/showrunner/browser_executor.py` — `BrowserExecutorConfig.point_autoscroll: bool = False`; `_point` honors it (two-stage: try no-scroll, then smooth-scroll-to-center).
- **Modify** `showrunner/showrunner/browser_director.py` — apply the kept `_text_click_matches_navigation_link` check to the AUTHORED target in `_build_authored_scene` (remove it from `_validate_authored_cue`).
- **Create** `showrunner/showrunner/episode_grounder.py` — the grounder.
- **Create** `showrunner/tests/test_episode_grounder.py` — grounder unit tests.
- **Modify** `showrunner/showrunner/browser_executor.py` test + `showrunner/tests/test_authored_shots.py` / `test_public_interactive_clicks.py` — only if needed (the director fix should make the 3 pass as-is; add one positive rule test).

---

## Task 1: Executor `point` self-scroll (config-gated)

**Files:**
- Modify: `showrunner/showrunner/browser_executor.py:32-48` (config) and `:288-306` (`_point`)
- Test: `showrunner/tests/test_browser_executor.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_browser_executor.py`:

```python
import pytest

from showrunner import browser_executor
from showrunner.browser_executor import BrowserActionResult, BrowserExecutorConfig
from showrunner.cues import BrowserCue


def test_config_point_autoscroll_defaults_off() -> None:
    assert BrowserExecutorConfig().point_autoscroll is False


@pytest.mark.asyncio
async def test_point_no_scroll_when_disabled(monkeypatch):
    """Reactive default: an offscreen point is a no-op (no scroll)."""
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = BrowserExecutorConfig(point_autoscroll=False)
    calls = {"resolve": []}

    async def fake_resolve(locator, target, *, scroll=True):
        calls["resolve"].append(scroll)
        raise browser_executor.BrowserActionError("offscreen")

    async def fake_runtime_target(t):
        return t

    monkeypatch.setattr(ex, "_resolve_runtime_target", fake_runtime_target, raising=False)
    monkeypatch.setattr(ex, "_resolve_locator_and_box", fake_resolve, raising=False)
    monkeypatch.setattr(ex, "_locator", lambda t: object(), raising=False)

    res = await ex._point(BrowserCue(op="point", target="text=Installation"))
    assert res.ok is True and res.detail == "offscreen_skipped"
    assert calls["resolve"] == [False]  # only the no-scroll attempt


@pytest.mark.asyncio
async def test_point_smooth_scrolls_when_enabled(monkeypatch):
    """Episode mode: an offscreen point scrolls the target to center, then points."""
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = BrowserExecutorConfig(point_autoscroll=True)
    calls = {"resolve": []}

    box = {"x": 10.0, "y": 20.0, "width": 100.0, "height": 30.0}

    async def fake_resolve(locator, target, *, scroll=True):
        calls["resolve"].append(scroll)
        if scroll is False:
            raise browser_executor.BrowserActionError("offscreen")
        return object(), box  # scroll=True succeeds

    async def fake_cursor_for_locator(locator, fallback="default"):
        return "default"

    async def fake_move(x, y, cursor):
        return None

    async def fake_idle(*, steps, cursor):
        return None

    async def fake_runtime_target(t):
        return t

    monkeypatch.setattr(ex, "_resolve_runtime_target", fake_runtime_target, raising=False)
    monkeypatch.setattr(ex, "_resolve_locator_and_box", fake_resolve, raising=False)
    monkeypatch.setattr(ex, "_cursor_for_locator", fake_cursor_for_locator, raising=False)
    monkeypatch.setattr(ex, "_move_cursor", fake_move, raising=False)
    monkeypatch.setattr(ex, "_idle_wander", fake_idle, raising=False)
    monkeypatch.setattr(ex, "_locator", lambda t: object(), raising=False)

    res = await ex._point(BrowserCue(op="point", target="text=Installation"))
    assert res.ok is True and res.detail != "offscreen_skipped"
    assert calls["resolve"] == [False, True]  # tried no-scroll, then scrolled
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_browser_executor.py -q -k point_autoscroll or test_point`
Expected: FAIL — `point_autoscroll` unknown / `_point` never retries with scroll.

- [ ] **Step 3: Implement**

In `BrowserExecutorConfig` (around line 48), add the field:

```python
    cursor_wander_px: int = 10
    cursor_wander_steps: int = 3
    # Episode mode: allow `point` to smooth-scroll its target to center when
    # offscreen (mirrors `_highlight`). Default OFF keeps the reactive path's
    # "points only land on the current viewport" behavior byte-for-byte.
    point_autoscroll: bool = False
```

Replace `_point` (lines 288-306) with the two-stage version:

```python
    async def _point(self, cue: BrowserCue) -> BrowserActionResult:
        target = await self._resolve_runtime_target(cue.target)
        locator = self._locator(target)
        # Stage 1: point WITHOUT scrolling — if the target is already on
        # screen, never move the page (reactive behavior).
        try:
            locator, box = await self._resolve_locator_and_box(locator, target, scroll=False)
        except BrowserActionError:
            # Stage 2 (episode mode only): smooth-scroll the target to center,
            # then point. This is the "point-first auto-scroll-to-center" model
            # — a deliberate, ordered camera move, not the old snap-back yank.
            if not self._cfg.point_autoscroll:
                return BrowserActionResult(op=cue.op, target=target, ok=True, detail="offscreen_skipped")
            try:
                locator, box = await self._resolve_locator_and_box(locator, target, scroll=True)
            except BrowserActionError:
                return BrowserActionResult(op=cue.op, target=target, ok=True, detail="offscreen_skipped")
        cursor = await self._cursor_for_locator(locator, fallback="default")
        await self._move_cursor(box["x"] + box["width"] * 0.84, box["y"] + box["height"] * 0.74, cursor)
        await self._idle_wander(steps=max(1, int(self._cfg.cursor_wander_steps)), cursor=cursor)
        return BrowserActionResult(op=cue.op, target=target, ok=True)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_browser_executor.py -q`
Expected: PASS. Existing executor tests still green (default OFF preserves behavior).

- [ ] **Step 5: Report.**

---

## Task 2: Director click-rule refinement (fix the 3 stale tests)

**Files:**
- Modify: `showrunner/showrunner/browser_director.py` (`_build_authored_scene` ~852-883 and `_validate_authored_cue` ~1114-1119)
- Test: `showrunner/tests/test_authored_shots.py` (add one positive rule test)

- [ ] **Step 1: Write the failing test**

The 3 currently-failing tests (`test_authored_scene_rejects_navigation_click_before_later_shot`, `test_authored_scene_allows_final_navigation_click_handoff`, `test_director_still_allows_green_clicks_unchanged`) are the regression target — they must go GREEN. Add ONE positive test to `showrunner/tests/test_authored_shots.py` proving the rule still fires on a literal `text=` click:

```python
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
```

- [ ] **Step 2: Run tests to verify the state**

Run: `cd showrunner && uv run pytest tests/test_authored_shots.py tests/test_public_interactive_clicks.py -q`
Expected: the 3 known failures still FAIL, and the new `test_authored_scene_rejects_literal_text_navigation_click` may PASS already (the rule currently checks the resolved target, and a literal `text=README.md` resolves to itself). Confirm the 3 failures, then fix.

- [ ] **Step 3: Implement the refinement**

In `browser_director.py`, **remove** the uncommitted check from `_validate_authored_cue` (the block that raises `text_navigation_click_rejected`, currently right after `if not cue.target: raise ... requires target`):

```python
            if not cue.target:
                raise BrowserSceneError(f"shot[{shot_index}] {cue.op} cue requires target")
            # (REMOVE the _text_click_matches_navigation_link block here.)
            _validate_snapshot_text_target(cue, snapshot, shot_index=shot_index)
```

In `_build_authored_scene`, add the check on the **authored** (pre-resolution) target, right after `cue = _resolve_authored_cue_target(original_cue, request.snapshot, shot_index=idx)` and `cue = _with_default_lead(cue)`:

```python
            cue = _resolve_authored_cue_target(original_cue, request.snapshot, shot_index=idx)
            cue = _with_default_lead(cue)
            # Reject a click the LLM hand-wrote as `text=<visible link>` — it
            # must use `element:N` (validated snapshot index) or `css=a[href...]`
            # so the destination is classifiable. We check the AUTHORED target,
            # not the resolved one: `element:N` legitimately resolves to a
            # text= selector and must NOT be rejected (it IS the recommended form).
            if original_cue.op == "click" and _text_click_matches_navigation_link(original_cue.target, request.snapshot):
                raise BrowserSceneError(
                    f"shot[{idx}] text_navigation_click_rejected: click target {original_cue.target!r} "
                    "matches a visible navigation link. Use `element:N` from current_viewport.visible_elements "
                    "or a stable `css=a[href...]` selector so the director can classify the destination."
                )
            if prev_op_was_scroll and cue.op not in _post_scroll_safe_ops:
                raise BrowserSceneError(
                    ...  # unchanged
                )
```

(Keep `_text_click_matches_navigation_link` itself unchanged.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_authored_shots.py tests/test_public_interactive_clicks.py -q`
Expected: the 3 previously-failing tests now PASS; the new positive test PASSES. Then `cd showrunner && uv run pytest -q` — **the suite is now fully green** (this is the task that clears the 3-failure baseline).

- [ ] **Step 5: Report** the full green summary line.

---

## Task 3: Uniqueness helpers (`_count_overlapping`, `_shortest_unique_span`)

**Files:**
- Create: `showrunner/showrunner/episode_grounder.py`
- Test: `showrunner/tests/test_episode_grounder.py`

- [ ] **Step 1: Write the failing test**

Create `showrunner/tests/test_episode_grounder.py`:

```python
from showrunner.episode_grounder import _count_overlapping, _shortest_unique_span


def test_count_overlapping_counts_all_occurrences() -> None:
    assert _count_overlapping("aaaa", "aa") == 3
    assert _count_overlapping("the install the install", "install") == 2
    assert _count_overlapping("nope", "x") == 0


def test_shortest_unique_span_returns_text_when_already_unique() -> None:
    ctx = "Run pip install bar to get started. Then import bar."
    assert _shortest_unique_span("pip install bar", ctx) == "pip install bar"


def test_shortest_unique_span_lengthens_until_unique() -> None:
    # "install" appears twice; lengthen until the span is unique.
    ctx = "First install the deps. Later install bar from pip and run."
    span = _shortest_unique_span("install", ctx)
    assert span is not None
    assert _count_overlapping(ctx.lower(), span.lower()) == 1
    assert span.lower().startswith("install")


def test_shortest_unique_span_none_when_text_absent() -> None:
    assert _shortest_unique_span("nonexistent phrase", "some other text") is None


def test_shortest_unique_span_respects_max_words() -> None:
    ctx = "a " * 50
    assert _shortest_unique_span("a", ctx, max_words=3) is None  # never unique within 3 words
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: FAIL — module/functions not defined.

- [ ] **Step 3: Implement** (ported verbatim from `episode-system-archive:showrunner/showrunner/episode_grounding.py`)

Create `showrunner/showrunner/episode_grounder.py`:

```python
"""Deterministic grounding: an EpisodePlan + one EvidenceBundle -> list[SegmentPlan].

No browser, no LLM. Each CueIntent becomes a cursor cue with a verified,
unique, live-resolving target — preferring a captured selector from the
bundle outline (css=#id / css=a[href], unique by construction), falling
back to a shortest-unique text= span, degrading to the section heading,
then skipping. `section` intents become scroll_to_anchor(target=id,
value=selector). Cues fire in narration order (= page order). Each scene
is validated with compile_segment (trim + drop-stale-anchor) and the
director's narration-safety net.
"""

from __future__ import annotations

import logging

from .browser_director import _reject_unsafe_narration
from .browser_director import BrowserSceneError
from .cues import BrowserCue
from .episode_author import CueIntent, EpisodePlan, Scene
from .episode_capture import EvidenceBundle, OutlineEntry
from .segment_plan import (
    MAX_SEGMENT_SPEECH_SEC,
    SegmentCue,
    SegmentPlan,
    SegmentPlanError,
    compile_segment,
    estimate_speech_seconds,
)

logger = logging.getLogger(__name__)

_MAX_TARGET_WORDS = 12


def _count_overlapping(haystack: str, needle: str) -> int:
    count = 0
    start = 0
    while True:
        pos = haystack.find(needle, start)
        if pos == -1:
            break
        count += 1
        start = pos + 1
    return count


def _shortest_unique_span(text: str, context: str, *, max_words: int = _MAX_TARGET_WORDS) -> str | None:
    """Shortest substring of `context` that starts at `text`, is <= max_words,
    and occurs exactly once. None if no such span exists. (The executor matches
    text= by first occurrence, so a non-unique span lands on the wrong element.)"""
    low_ctx = context.lower()
    low_text = text.strip().lower()
    if not low_text:
        return None
    start = low_ctx.find(low_text)
    if start < 0:
        return None
    if _count_overlapping(low_ctx, low_text) == 1 and len(low_text.split()) <= max_words:
        return context[start:start + len(low_text)]
    tail = context[start:]
    words = tail.split()
    for n in range(len(low_text.split()), min(max_words, len(words) - 1) + 1):
        span = " ".join(words[:n])
        if _count_overlapping(low_ctx, span.lower()) == 1:
            return span
    return None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 4: Single-intent grounding (`_ground_intent`)

**Files:**
- Modify: `showrunner/showrunner/episode_grounder.py`
- Test: `showrunner/tests/test_episode_grounder.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_grounder.py`:

```python
from showrunner.browser_director import PageSnapshot, RepoAnchor, RepoMap
from showrunner.episode_author import CueIntent
from showrunner.episode_capture import EvidenceBundle, OutlineEntry
from showrunner.episode_grounder import _ground_intent


def _bundle(readme: str, outline=(), anchors=()) -> EvidenceBundle:
    snap = PageSnapshot(
        url="https://github.com/foo/bar",
        repo_map=RepoMap(owner="foo", name="bar", anchors=tuple(anchors)),
    )
    return EvidenceBundle(repo_url="https://github.com/foo/bar", snapshot=snap, readme_text=readme, outline=tuple(outline))


def test_ground_section_intent_emits_scroll_to_anchor_with_selector() -> None:
    anchors = (RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),)
    bundle = _bundle("Installation\npip install bar", anchors=anchors)
    intent = CueIntent(kind="section", text="Installation", anchor="install section")
    cue = _ground_intent(intent, narration="Let's open the install section now.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "scroll_to_anchor"
    assert cue.cue.target == "readme-heading-01"     # Landmine #2: target = anchor id
    assert cue.cue.value == "css=#installation"       # Landmine #2: value = live selector
    assert cue.anchor == "install section"


def test_ground_quote_intent_prefers_unique_text_span_highlight() -> None:
    bundle = _bundle("The hero claim is an agentic framework for everything.")
    intent = CueIntent(kind="quote", text="agentic framework", anchor="agentic framework")
    cue = _ground_intent(intent, narration="The pitch says agentic framework, sure.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "highlight"
    assert cue.cue.target == "text=agentic framework"


def test_ground_item_intent_prefers_outline_css_selector() -> None:
    outline = (OutlineEntry(order=0, kind="link", text="Live demo", selector="css=a[href='https://bar.example']", y_offset=2400),)
    bundle = _bundle("See the Live demo for details.", outline=outline)
    intent = CueIntent(kind="link", text="Live demo", anchor="Live demo")
    cue = _ground_intent(intent, narration="There's a Live demo linked right here.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == "css=a[href='https://bar.example']"  # captured selector wins over text=


def test_ground_item_degrades_to_section_heading_when_not_unique() -> None:
    # "install" is not uniquely spannable; degrade to pointing at its section heading.
    anchors = (RepoAnchor(id="readme-heading-01", kind="readme_heading", label="Installation", selector="css=#installation"),)
    outline = (OutlineEntry(order=0, kind="code", text="install", selector="text=install", section_id="css=#installation", y_offset=2400),)
    bundle = _bundle("install the thing, then install again, then install more", outline=outline, anchors=anchors)
    intent = CueIntent(kind="item", text="install", anchor="install")
    cue = _ground_intent(intent, narration="The install steps are a mess here.", bundle=bundle)
    assert cue is not None
    assert cue.cue.op == "point"
    assert cue.cue.target == "css=#installation"  # degraded to the section heading selector


def test_ground_intent_skips_when_anchor_not_in_narration() -> None:
    bundle = _bundle("agentic framework")
    intent = CueIntent(kind="quote", text="agentic framework", anchor="totally absent phrase")
    assert _ground_intent(intent, narration="nothing matches", bundle=bundle) is None


def test_ground_intent_skips_when_ungroundable() -> None:
    bundle = _bundle("some unrelated readme text")
    intent = CueIntent(kind="quote", text="missing quote", anchor="missing quote")
    # anchor "missing quote" not in narration -> None; even if it were, no span.
    assert _ground_intent(intent, narration="we mention missing quote here", bundle=bundle) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: FAIL — `_ground_intent` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_grounder.py`:

```python
def _pick_anchor(intent: CueIntent, narration: str) -> str | None:
    """The narration phrase the cue fires on. Must be a substring of the
    narration (compile_segment requires it)."""
    low = narration.lower()
    if intent.anchor and intent.anchor.lower() in low:
        return intent.anchor
    if intent.text and intent.text.lower() in low:
        return intent.text
    return None


def _outline_entry_for(text: str, bundle: EvidenceBundle) -> OutlineEntry | None:
    """Best outline match for an intent's text: exact (case-insensitive) first,
    then containment."""
    low = text.strip().lower()
    if not low:
        return None
    for e in bundle.outline:
        if e.text.strip().lower() == low:
            return e
    for e in bundle.outline:
        if low in e.text.strip().lower() or e.text.strip().lower() in low:
            return e
    return None


def _anchor_by_id_or_label(key: str | None, bundle: EvidenceBundle):
    """Resolve a RepoAnchor by id, then by case-insensitive label."""
    if not key:
        return None
    for a in bundle.anchors:
        if a.id == key:
            return a
    low = key.strip().lower()
    for a in bundle.anchors:
        if a.label and a.label.strip().lower() == low:
            return a
    # also allow a section_id of the css=#id form to match an anchor's selector
    for a in bundle.anchors:
        if a.selector and a.selector == key:
            return a
    return None


def _section_cue(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """`section` intent -> scroll_to_anchor(target=id, value=selector). Landmine #2."""
    a = _anchor_by_id_or_label(intent.text, bundle)
    if a is None:
        return None
    selector = (a.selector or "").strip()
    if not selector:
        logger.warning("episode.scroll_anchor_dropped", extra={"text": intent.text})
        return None
    return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op="scroll_to_anchor", target=a.id, value=selector))


def _degrade_to_section(intent: CueIntent, anchor_phrase: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """Receipt won't ground uniquely -> point at the section heading it belongs
    to (a stable css=#id), so the cursor still lands somewhere meaningful."""
    entry = _outline_entry_for(intent.text, bundle)
    section_id = entry.section_id if entry is not None else None
    a = _anchor_by_id_or_label(section_id, bundle)
    if a is None or not (a.selector or "").strip():
        return None
    return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op="point", target=a.selector.strip()))


def _ground_intent(intent: CueIntent, *, narration: str, bundle: EvidenceBundle) -> SegmentCue | None:
    """Map ONE CueIntent to a SegmentCue, or None (degrade chain exhausted)."""
    anchor_phrase = _pick_anchor(intent, narration)
    if anchor_phrase is None:
        return None

    if intent.kind == "section":
        return _section_cue(intent, anchor_phrase, bundle)

    op = "highlight" if intent.kind == "quote" else "point"

    # 1. Prefer a captured css= selector from the outline (unique by construction).
    entry = _outline_entry_for(intent.text, bundle)
    if entry is not None and entry.selector.startswith("css="):
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=entry.selector))

    # 2. Shortest-unique text= span from the README body.
    span = _shortest_unique_span(intent.text, bundle.readme_text)
    if span is not None:
        return SegmentCue(anchor=anchor_phrase, cue=BrowserCue(op=op, target=f"text={span}"))

    # 3. Degrade: point at the section heading the receipt belongs to.
    return _degrade_to_section(intent, anchor_phrase, bundle)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 5: Scene grounding (`_ground_scene`)

**Files:**
- Modify: `showrunner/showrunner/episode_grounder.py`
- Test: `showrunner/tests/test_episode_grounder.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_grounder.py`:

```python
from showrunner.episode_author import Scene
from showrunner.episode_grounder import _ground_scene
from showrunner.segment_plan import compile_segment


def test_ground_scene_builds_compilable_segment_plan() -> None:
    bundle = _bundle("The hero claim is an agentic framework. Install is pip install bar.")
    scene = Scene(
        beat="claim",
        narration="The pitch says agentic framework. Install is pip install bar, fine.",
        cue_intents=(
            CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),
            CueIntent(kind="quote", text="pip install bar", anchor="pip install bar"),
        ),
    )
    plan = _ground_scene(scene, bundle)
    assert plan is not None
    assert plan.source == "episode"
    assert [c.cue.op for c in plan.cues] == ["highlight", "highlight"]
    # the result actually compiles (anchors are substrings, under the cap)
    compile_segment(plan)


def test_ground_scene_drops_stale_anchor_cues_after_trim() -> None:
    # A very long narration forces a trim; a cue anchored only to the trimmed
    # tail must be dropped so compile_segment doesn't raise.
    tail_sentence = " The tail mentions trailing receipt here at the very end."
    body = "x " * 5 + "trailing receipt"
    long_narration = ("This opening sentence is padded out. " * 12) + tail_sentence
    bundle = _bundle(body)
    scene = Scene(
        beat="x",
        narration=long_narration,
        cue_intents=(CueIntent(kind="item", text="trailing receipt", anchor="trailing receipt"),),
    )
    plan = _ground_scene(scene, bundle)
    assert plan is not None
    # narration was trimmed under the cap, and the now-stale cue was dropped
    from showrunner.segment_plan import estimate_speech_seconds, MAX_SEGMENT_SPEECH_SEC
    assert estimate_speech_seconds(plan.narration) <= MAX_SEGMENT_SPEECH_SEC
    compile_segment(plan)  # does not raise


def test_ground_scene_returns_none_for_empty_narration() -> None:
    assert _ground_scene(Scene(beat="x", narration="   ", cue_intents=()), _bundle("y")) is None


def test_ground_scene_rejects_unsafe_narration() -> None:
    # Reuse the director's narration safety net (e.g. "let me sign in").
    bundle = _bundle("y")
    scene = Scene(beat="x", narration="Let me sign in and enter the password to continue.", cue_intents=())
    assert _ground_scene(scene, bundle) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: FAIL — `_ground_scene` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_grounder.py`:

```python
import re


def _trim_narration_to_cap(narration: str) -> str:
    """Drop trailing sentences until under the speech cap (deterministic)."""
    parts = re.split(r"(?<=[.!?])\s+", narration.strip())
    while parts and estimate_speech_seconds(" ".join(parts)) > MAX_SEGMENT_SPEECH_SEC:
        parts.pop()
    return " ".join(parts).strip()


def _drop_stale_anchor_cues(narration: str, cues: tuple[SegmentCue, ...]) -> tuple[SegmentCue, ...]:
    low = narration.lower()
    return tuple(c for c in cues if c.anchor.lower() in low)


def _ground_scene(scene: Scene, bundle: EvidenceBundle) -> SegmentPlan | None:
    narration = scene.narration.strip()
    if not narration:
        return None

    # Narration safety net (reuse the director's banned-phrase guard).
    try:
        _reject_unsafe_narration(narration)
    except BrowserSceneError as e:
        logger.warning("episode.scene_unsafe", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None

    cues: list[SegmentCue] = []
    for intent in scene.cue_intents:
        gc = _ground_intent(intent, narration=narration, bundle=bundle)
        if gc is not None:
            cues.append(gc)

    # Trim to the cap, then drop any cue whose anchor fell off in the trim.
    if estimate_speech_seconds(narration) > MAX_SEGMENT_SPEECH_SEC:
        narration = _trim_narration_to_cap(narration)
    safe_cues = _drop_stale_anchor_cues(narration, tuple(cues))

    plan = SegmentPlan(
        title=scene.beat or "episode",
        narration=narration,
        cues=safe_cues,
        source="episode",
    )
    try:
        compile_segment(plan)
    except SegmentPlanError as e:
        logger.warning("episode.scene_rejected", extra={"beat": scene.beat, "error": str(e)[:160]})
        return None
    return plan
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: PASS.

- [ ] **Step 5: Report.**

---

## Task 6: `ground_episode` — full episode + backward-jump + density logs

**Files:**
- Modify: `showrunner/showrunner/episode_grounder.py`
- Test: `showrunner/tests/test_episode_grounder.py`

- [ ] **Step 1: Write the failing test**

Add to `showrunner/tests/test_episode_grounder.py`:

```python
import logging

from showrunner.episode_author import EpisodePlan, Verdict
from showrunner.episode_grounder import ground_episode


def test_ground_episode_grounds_all_scenes_in_order() -> None:
    bundle = _bundle("agentic framework. pip install bar. Live demo here.")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="The pitch says agentic framework, sure.",
                  cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),)),
            Scene(beat="install", narration="Install is pip install bar, copy-paste clean.",
                  cue_intents=(CueIntent(kind="quote", text="pip install bar", anchor="pip install bar"),)),
        ),
        verdict=Verdict(score=33, line="Needs receipts."),
    )
    segs = ground_episode(plan, bundle)
    assert [s.title for s in segs] == ["claim", "install"]
    assert all(s.source == "episode" for s in segs)
    assert segs[0].cues[0].cue.target == "text=agentic framework"


def test_ground_episode_skips_unusable_scene_keeps_rest() -> None:
    bundle = _bundle("agentic framework")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="empty", narration="   ", cue_intents=()),  # dropped
            Scene(beat="claim", narration="The pitch says agentic framework.",
                  cue_intents=(CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),)),
        ),
        verdict=Verdict(score=10, line="x"),
    )
    segs = ground_episode(plan, bundle)
    assert [s.title for s in segs] == ["claim"]


def test_ground_episode_logs_under_grounded(caplog) -> None:
    bundle = _bundle("only one groundable thing: agentic framework")
    plan = EpisodePlan(
        scenes=(
            Scene(beat="claim", narration="We mention agentic framework but also two absent receipts here.",
                  cue_intents=(
                      CueIntent(kind="quote", text="agentic framework", anchor="agentic framework"),
                      CueIntent(kind="quote", text="absent one", anchor="absent receipts"),
                      CueIntent(kind="quote", text="absent two", anchor="absent receipts"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    with caplog.at_level(logging.WARNING):
        ground_episode(plan, bundle)
    assert any("episode.under_grounded" in r.message or "under_grounded" in str(r.args) for r in caplog.records)


def test_ground_episode_logs_backward_jump(caplog) -> None:
    # cue 2 targets a y far ABOVE cue 1 -> backward jump logged (not reordered).
    outline = (
        OutlineEntry(order=0, kind="heading", text="Top heading", selector="css=#top", y_offset=200),
        OutlineEntry(order=1, kind="heading", text="Bottom heading", selector="css=#bottom", y_offset=5000),
    )
    bundle = _bundle("Top heading ... Bottom heading", outline=outline)
    plan = EpisodePlan(
        scenes=(
            Scene(beat="x", narration="First the Bottom heading, then back to the Top heading.",
                  cue_intents=(
                      CueIntent(kind="item", text="Bottom heading", anchor="Bottom heading"),
                      CueIntent(kind="item", text="Top heading", anchor="Top heading"),
                  )),
        ),
        verdict=Verdict(score=20, line="x"),
    )
    with caplog.at_level(logging.INFO):
        ground_episode(plan, bundle)
    assert any("episode.backward_jump" in r.message or "backward_jump" in str(r.args) for r in caplog.records)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: FAIL — `ground_episode` not defined.

- [ ] **Step 3: Implement**

Add to `showrunner/showrunner/episode_grounder.py`:

```python
def _y_of_cue(cue: SegmentCue, bundle: EvidenceBundle) -> float | None:
    """Best-effort vertical position of a cue's target, from the outline."""
    target = (cue.cue.value or cue.cue.target or "").strip()
    if not target:
        return None
    # scroll_to_anchor carries the selector in `value`; others in `target`.
    for e in bundle.outline:
        if e.selector and (e.selector == target or e.selector == cue.cue.target):
            return e.y_offset
        if target.startswith("text=") and e.text and e.text.lower() in target[len("text="):].lower():
            return e.y_offset
    return None


def _log_backward_jumps(plan: SegmentPlan, bundle: EvidenceBundle) -> None:
    last_y: float | None = None
    for c in plan.cues:
        y = _y_of_cue(c, bundle)
        if y is None:
            continue
        if last_y is not None and y < last_y - 200:  # >200px upward = a real backward move
            logger.info(
                "episode.backward_jump",
                extra={"title": plan.title, "from_y": last_y, "to_y": y, "anchor": c.anchor},
            )
        last_y = y


def _log_density(scene: Scene, plan: SegmentPlan) -> None:
    passive = sum(1 for c in plan.cues if c.cue.op in ("point", "highlight"))
    named = len(scene.cue_intents)
    if named >= 2 and passive < named - 1:
        logger.warning(
            "episode.under_grounded",
            extra={"title": plan.title, "named_receipts": named, "passive_cues": passive},
        )


def ground_episode(plan: EpisodePlan, bundle: EvidenceBundle) -> list[SegmentPlan]:
    """EpisodePlan -> ordinary SegmentPlans the reactive runtime consumes.

    The verdict (plan.verdict) travels separately with the EpisodePlan; the
    grounder only produces the scenes. Scenes that can't be grounded/compiled
    are skipped (the caller falls back to reactive if the result is empty)."""
    segments: list[SegmentPlan] = []
    for scene in plan.scenes:
        seg = _ground_scene(scene, bundle)
        if seg is None:
            continue
        _log_density(scene, seg)
        _log_backward_jumps(seg, bundle)
        segments.append(seg)
    logger.info(
        "episode.grounded url=%s scenes_in=%s scenes_out=%s verdict_score=%s",
        bundle.repo_url, len(plan.scenes), len(segments), plan.verdict.score,
    )
    return segments
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd showrunner && uv run pytest tests/test_episode_grounder.py -q`
Expected: PASS (all grounder tests).

- [ ] **Step 5: Final report**

Run the full suite: `cd showrunner && uv run pytest -q`. Report: every file changed/created, the full summary line (should now be **fully green** — Task 2 cleared the 3 failures and nothing new failed), and any uncertainty. Note that the JS-dependent capture (Plan 1) + the live point-self-scroll behavior still need a browser smoke before relying on them on stream.

---

## Self-Review (done by plan author)

- **Spec coverage:** Implements locked-decisions #1 (point-first auto-scroll-to-center), #2 (`scroll_to_anchor` value=selector via `_section_cue`), #5 (uniqueness + degradation ladder; prefers captured selectors per the research's #1 lever), #9 (reuse narration safety; no `_build_authored_scene` scroll-last rejection because the grounder emits no page-changing cues in v1), and the "fix the 3 stale director tests" item. Drops the heavy `CompiledChunk`/dependency/`Episode` machinery (returns `list[SegmentPlan]`).
- **Placeholder scan:** none — full code in every step.
- **Type consistency:** consumes `EpisodePlan`/`Scene`/`CueIntent`/`Verdict` (Plan 2) and `EvidenceBundle`/`OutlineEntry` (Plan 1) exactly as defined. Produces `SegmentPlan`/`SegmentCue`/`BrowserCue` matching the live types. `_ground_intent` returns `SegmentCue | None`; `_ground_scene` returns `SegmentPlan | None`; `ground_episode` returns `list[SegmentPlan]`.
- **Reactive safety:** the two reactive-touching edits are config-gated (point) and behavior-preserving-for-element:N (director rule). Task 2 brings the suite fully green. No change to `STABLE_SYSTEM_PROMPT`, runtime, pusher, or pipeline.
- **Known limitation (honest):** the degrade-to-section step depends on the outline carrying `section_id`s that map to `repo_map` anchors; on pages where the heading has no DOM id, the anchor selector is `text=label` and may itself be non-unique — in that case the cue is skipped (safe). The backward-jump check is observability only (logs; does not reorder, because cue order is pinned to spoken-word order). Both want a live-browser smoke before stream.

---

## Next

Plan 4 — **Scene queue + push through the reactive runtime**: wire `capture_repo → author_episode → ground_episode` into the loop behind an `episode_mode` flag, feed the grounded `SegmentPlan`s through the existing `_planned_slot`/pusher one at a time, add a URL-match divergence guard, add `CommitQueue.discard(segment_id)` (Landmine #6), and fall back to the reactive planner on author/ground failure or empty output. Then Plan 5 (chat transfer), Plan 6 (memory), Plan 7 (verdict persistence).

## Execution Handoff

Plan 3 complete and saved. Options:
1. **Subagent-driven** (recommended) — fresh subagent per task, review between.
2. **Inline** — run Tasks 1–6 here with checkpoints.
3. **Write Plan 4 (runtime wiring) next** — keep planning.

Either build path: report-only, no commits.
