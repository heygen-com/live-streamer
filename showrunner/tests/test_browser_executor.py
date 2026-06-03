import pytest

import showrunner.browser_executor as browser_executor_module
from showrunner.browser_executor import (
    BrowserExecutor,
    BrowserExecutorConfig,
    _CURSOR_ASSETS,
    _cursor_data_urls,
    _cursor_kind_from_css,
    _normalize_navigable_url,
    _parking_position,
    _parse_scroll_amount,
    _parse_wait_ms,
    _point_in_rect,
    _scroll_posture_rect,
    _scroll_deltas,
    _text_needle,
)
from showrunner.browser_director import PageSnapshot


def test_parse_scroll_amount_named_directions():
    assert _parse_scroll_amount("down") > 0
    assert _parse_scroll_amount("up") < 0


def test_parse_scroll_amount_accepts_integer_string():
    assert _parse_scroll_amount("-250") == -250


def test_parse_scroll_amount_has_small_and_far_variants():
    small = _parse_scroll_amount("small_down", viewport_height=1000)
    standard = _parse_scroll_amount("down", viewport_height=1000)
    far = _parse_scroll_amount("far_down", viewport_height=1000)

    assert 0 < small < standard < far


def test_scroll_deltas_ease_and_sum_to_amount():
    deltas = _scroll_deltas(917, max_step=95, base_delay_ms=18)

    assert sum(delta for delta, _ in deltas) == 917
    assert len(deltas) > 8
    assert deltas[0][0] < max(delta for delta, _ in deltas)


def test_parse_wait_ms_bounds_values():
    assert _parse_wait_ms("250") == 250
    assert _parse_wait_ms("-10") == 0
    assert _parse_wait_ms("999999") == 10_000


def test_cursor_assets_are_embedded_as_svg_data_urls():
    data_urls = _cursor_data_urls()

    assert set(data_urls) == set(_CURSOR_ASSETS)
    assert data_urls["default"].startswith("data:image/svg+xml;base64,")
    assert data_urls["handpointing"].startswith("data:image/svg+xml;base64,")
    assert data_urls["textcursor"].startswith("data:image/svg+xml;base64,")


def test_parking_position_avoids_top_navigation_hover_zone():
    x, y = _parking_position({"width": 1280, "height": 800})

    assert x == 24
    assert y == 776


def test_scroll_posture_rect_matches_center_content_zone():
    rect = _scroll_posture_rect(1000, 800)

    assert _point_in_rect((500, 420), rect)
    assert not _point_in_rect((24, 776), rect)


def test_cursor_kind_from_css_maps_native_browser_cursors():
    assert _cursor_kind_from_css("pointer") == "handpointing"
    assert _cursor_kind_from_css("text") == "textcursor"
    assert _cursor_kind_from_css("grab") == "handopen"
    assert _cursor_kind_from_css("not-allowed") == "notallowed"
    assert _cursor_kind_from_css("auto", fallback="default") == "default"


def test_normalize_navigable_url_rejects_dom_targets_and_accepts_urls():
    assert _normalize_navigable_url("text=Jump to deep section") == ""
    assert _normalize_navigable_url("github.com/microsoft/playwright") == "https://github.com/microsoft/playwright"
    assert _normalize_navigable_url("http://127.0.0.1:8788/fixture") == "http://127.0.0.1:8788/fixture"


def test_text_needle_extracts_plain_text_targets():
    assert _text_needle("text=Realtime Path") == "Realtime Path"
    assert _text_needle("Realtime Path") == "Realtime Path"
    assert _text_needle("css=#headline") == ""


def test_headed_executor_uses_native_viewport_by_default():
    executor = BrowserExecutor(BrowserExecutorConfig(headless=False))

    assert executor._use_native_viewport() is True  # noqa: SLF001


def test_headed_executor_can_force_emulated_viewport():
    executor = BrowserExecutor(BrowserExecutorConfig(headless=False, use_native_viewport=False))

    assert executor._use_native_viewport() is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_viewport_size_reads_native_inner_dimensions_when_no_playwright_viewport():
    class _FakePage:
        viewport_size = None

        async def evaluate(self, _script):
            return {"width": 1496, "height": 776}

    executor = BrowserExecutor(BrowserExecutorConfig(viewport_width=1920, viewport_height=1080))
    executor._pages = [_FakePage()]  # noqa: SLF001

    assert await executor.viewport_size() == {"width": 1496, "height": 776}


@pytest.mark.asyncio
async def test_reset_browser_zoom_uses_platform_hotkey(monkeypatch):
    class _FakeKeyboard:
        def __init__(self):
            self.pressed: list[str] = []

        async def press(self, combo: str):
            self.pressed.append(combo)

    class _FakePage:
        viewport_size = {"width": 1000, "height": 800}

        def __init__(self):
            self.keyboard = _FakeKeyboard()

        async def wait_for_timeout(self, _ms):
            return None

    page = _FakePage()
    executor = BrowserExecutor()
    executor._pages = [page]  # noqa: SLF001
    monkeypatch.setattr(browser_executor_module.platform, "system", lambda: "Darwin")

    await executor._reset_browser_zoom()  # noqa: SLF001

    assert page.keyboard.pressed == ["Meta+0"]


@pytest.mark.asyncio
async def test_executor_resolves_element_index_targets_from_current_snapshot(monkeypatch):
    executor = BrowserExecutor()

    async def fake_snapshot():
        return PageSnapshot(
            url="https://example.com",
            viewport_elements=({"index": 3, "selector": "css=#target", "text": "Target"},),
        )

    monkeypatch.setattr(executor, "snapshot", fake_snapshot)

    assert await executor._resolve_runtime_target("element:3") == "css=#target"  # noqa: SLF001


@pytest.mark.asyncio
async def test_visible_wander_after_page_change_stays_inside_center_rectangle(monkeypatch):
    class _FakePage:
        viewport_size = {"width": 1000, "height": 800}

        async def wait_for_timeout(self, _ms):
            return None

    executor = BrowserExecutor(BrowserExecutorConfig(viewport_width=1000, viewport_height=800))
    executor._pages = [_FakePage()]  # noqa: SLF001
    executor._cursor_pos = (24.0, 776.0)  # noqa: SLF001
    moves: list[tuple[float, float]] = []

    async def fake_move(x, y, cursor="default"):
        executor._cursor_pos = (float(x), float(y))  # noqa: SLF001
        moves.append((float(x), float(y)))

    monkeypatch.setattr(executor, "_move_cursor", fake_move)

    await executor._visible_wander(duration_ms=900)  # noqa: SLF001

    rect = _scroll_posture_rect(1000, 800)
    assert moves
    assert all(_point_in_rect(move, rect) for move in moves)


@pytest.mark.asyncio
async def test_read_scan_scrolls_to_readme_then_sweeps_and_scrolls(monkeypatch):
    """read_scan first scrolls the README into view, then per beat sweeps the
    TOP readable line(s) left→right (skipping non-readable chrome) and scrolls
    DOWN — so the cursor and the page move down the README together."""
    from showrunner.cues import BrowserCue

    class _FakePage:
        viewport_size = {"width": 1000, "height": 800}

        async def wait_for_timeout(self, _ms):
            return None

    executor = BrowserExecutor(BrowserExecutorConfig(viewport_width=1000, viewport_height=800))
    executor._pages = [_FakePage()]  # noqa: SLF001
    executor._cursor_pos = (24.0, 40.0)  # noqa: SLF001

    scrolled_to_readme: list[bool] = []

    async def fake_scroll_readme(*_a, **_k):
        scrolled_to_readme.append(True)

    monkeypatch.setattr(executor, "_scroll_readme_into_view", fake_scroll_readme)

    async def fake_snapshot(*_a, **_k):
        return PageSnapshot(
            url="https://github.com/x/y",
            viewport_elements=(
                {"text": "heading", "affordances": ["read"], "x": 60, "y": 400, "width": 500, "height": 28},
                {"text": "para", "affordances": ["read"], "x": 60, "y": 120, "width": 600, "height": 40},
                {"text": "Star", "affordances": ["click"], "x": 820, "y": 80, "width": 60, "height": 20},
                {"text": "item", "affordances": ["read"], "x": 80, "y": 250, "width": 400, "height": 22},
            ),
        )

    monkeypatch.setattr(executor, "snapshot", fake_snapshot)

    moves: list[tuple[float, float]] = []

    async def fake_move_locked(x, y, cursor="default"):
        executor._cursor_pos = (float(x), float(y))  # noqa: SLF001
        moves.append((float(x), float(y)))

    monkeypatch.setattr(executor, "_move_cursor_locked", fake_move_locked)

    scrolls: list[int] = []

    async def fake_smooth_scroll(amount):
        scrolls.append(int(amount))

    monkeypatch.setattr(executor, "_smooth_scroll", fake_smooth_scroll)

    result = await executor._read_scan(BrowserCue(op="read_scan", value="2400"))  # noqa: SLF001

    assert result.ok and result.detail.startswith("scanned:")
    assert scrolled_to_readme == [True]            # got onto the README before reading
    assert scrolls and all(a > 0 for a in scrolls)  # scrolled DOWN as it read
    assert moves                                    # swept at least one line
    # Within a snapshot it reads the TOP readable line first (y=120 para),
    # never the x=820 Star chip; each sweep starts at the left reading edge.
    assert moves[0][1] < 200                        # first line read is near the top
    for i in range(0, len(moves) - 1, 2):
        left_x, right_x = moves[i][0], moves[i + 1][0]
        assert left_x < 200                         # reading edge, not the x=820 chip
        assert right_x > left_x                     # swept left→right across the line


@pytest.mark.asyncio
async def test_read_scan_falls_back_to_drift_when_no_readable_lines(monkeypatch):
    """No 'read' lines (e.g. a virtualized code blob) → free drift, still ok."""
    from showrunner.cues import BrowserCue

    class _FakePage:
        viewport_size = {"width": 1000, "height": 800}

        async def wait_for_timeout(self, _ms):
            return None

    executor = BrowserExecutor(BrowserExecutorConfig(viewport_width=1000, viewport_height=800))
    executor._pages = [_FakePage()]  # noqa: SLF001
    executor._cursor_pos = (24.0, 400.0)  # noqa: SLF001

    async def fake_scroll_readme(*_a, **_k):
        return None

    monkeypatch.setattr(executor, "_scroll_readme_into_view", fake_scroll_readme)

    async def fake_snapshot(*_a, **_k):
        return PageSnapshot(url="https://github.com/x/y/blob/main/a.py", viewport_elements=())

    monkeypatch.setattr(executor, "snapshot", fake_snapshot)

    async def fake_smooth_scroll(amount):
        return None

    monkeypatch.setattr(executor, "_smooth_scroll", fake_smooth_scroll)
    drifted: list = []

    async def fake_visible_wander(*, duration_ms):
        drifted.append(duration_ms)

    monkeypatch.setattr(executor, "_visible_wander", fake_visible_wander)

    result = await executor._read_scan(BrowserCue(op="read_scan", value="6000"))  # noqa: SLF001

    assert result.ok and result.detail == "scan_fallback"
    assert drifted == [6000]


@pytest.mark.asyncio
async def test_point_offscreen_target_is_noop_not_scroll(monkeypatch):
    """`point` must NEVER scroll the page to reach an offscreen target
    (that yanked the page back to the top sidebar). It resolves with
    scroll=False; if the target isn't in the current viewport it's a
    harmless no-op — the cursor never moves and the page never scrolls."""
    from showrunner.browser_executor import BrowserActionError
    from showrunner.cues import BrowserCue

    executor = BrowserExecutor()
    moved: list = []

    async def fake_resolve_runtime_target(target):
        return target

    def fake_locator(target):
        return object()

    async def fake_resolve_locator_and_box(locator, target, *, scroll=True):
        # The whole point of the fix: point resolves with scroll=False.
        assert scroll is False, "point must resolve without scrolling the page"
        raise BrowserActionError(f"target is not visible in current viewport: {target}")

    async def fake_move_cursor(*args, **kwargs):
        moved.append(args)

    monkeypatch.setattr(executor, "_resolve_runtime_target", fake_resolve_runtime_target)
    monkeypatch.setattr(executor, "_locator", fake_locator)
    monkeypatch.setattr(executor, "_resolve_locator_and_box", fake_resolve_locator_and_box)
    monkeypatch.setattr(executor, "_move_cursor", fake_move_cursor)

    result = await executor._point(BrowserCue(op="point", target="text=About"))

    # 2026-06-01: a no-box point is now surfaced as skipped (ok stays True so it
    # never trips the failure breaker), not a silent result=ok no-op.
    assert result.ok is True
    assert result.skipped is True
    assert result.detail == "point_no_box"
    assert not moved, "offscreen point must not move the cursor or scroll"


# ─── Episode v2 Plan 1, Task 1: snapshot(*, limits=) ────────────────────────

from showrunner import browser_executor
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
    setattr(ex, "_page_for_test", sentinel_page)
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


# ─── Plan 3 Task 1: point self-scroll (config-gated) ────────────────────────

from showrunner.browser_executor import BrowserExecutorConfig as _BEC  # noqa: E402


def test_config_point_autoscroll_defaults_off() -> None:
    assert _BEC().point_autoscroll is False


@pytest.mark.asyncio
async def test_point_no_scroll_when_disabled(monkeypatch):
    """Reactive default: an offscreen point is a no-op (no scroll)."""
    from showrunner.cues import BrowserCue
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC(point_autoscroll=False)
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
    assert res.ok is True and res.skipped is True and res.detail == "point_no_box"
    assert calls["resolve"] == [False]  # only the no-scroll attempt


@pytest.mark.asyncio
async def test_point_zero_area_box_is_skipped(monkeypatch):
    """A resolved-but-degenerate box (0×0, e.g. GitHub's file-row <a> truncate
    container) must be surfaced as skipped/point_zero_box with NO cursor move —
    not a successful point that travels nowhere (the file-tree no-op bug)."""
    from showrunner.cues import BrowserCue
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC(point_autoscroll=True)
    moved: list = []

    async def fake_resolve(locator, target, *, scroll=True, force_center=False):
        return object(), {"x": 100.0, "y": 200.0, "width": 0.0, "height": 0.0}

    async def fake_runtime_target(t):
        return t

    async def fake_move(*a, **k):
        moved.append(a)

    monkeypatch.setattr(ex, "_resolve_runtime_target", fake_runtime_target, raising=False)
    monkeypatch.setattr(ex, "_resolve_locator_and_box", fake_resolve, raising=False)
    monkeypatch.setattr(ex, "_locator", lambda t: object(), raising=False)
    monkeypatch.setattr(ex, "_move_cursor", fake_move, raising=False)

    res = await ex._point(BrowserCue(op="point", target="text=AGENTS.md"))
    assert res.ok is True and res.skipped is True and res.detail == "point_zero_box"
    assert not moved, "a zero-area box must not move the cursor"


@pytest.mark.asyncio
async def test_point_smooth_scrolls_when_enabled(monkeypatch):
    """Episode mode: point ALWAYS smooth-scrolls-to-center first (force_center=True).

    Even visible-at-the-edge targets get re-centered so the cursor lands
    in the comfortable middle band, not at the top/bottom of the viewport.
    The browser's scrollIntoView is a no-op when already centered, so this
    is safe for already-comfortable targets.
    """
    from showrunner.cues import BrowserCue
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC(point_autoscroll=True)
    calls = {"resolve": []}

    box = {"x": 10.0, "y": 20.0, "width": 100.0, "height": 30.0}

    async def fake_resolve(locator, target, *, scroll=True, force_center=False):
        calls["resolve"].append({"scroll": scroll, "force_center": force_center})
        return object(), box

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
    # Episode mode skips the no-scroll first try and goes straight to
    # smooth-scroll-to-center with force_center=True.
    assert calls["resolve"] == [{"scroll": True, "force_center": True}]


@pytest.mark.asyncio
async def test_point_offscreen_in_episode_mode_returns_skipped(monkeypatch):
    """Episode mode: if the target can't be resolved even with smooth-scroll
    (truly missing from the DOM), return offscreen_skipped — the cursor
    stays put, no error."""
    from showrunner.cues import BrowserCue
    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC(point_autoscroll=True)

    async def fake_resolve(locator, target, *, scroll=True, force_center=False):
        raise browser_executor.BrowserActionError("locator not found")

    async def fake_runtime_target(t):
        return t

    monkeypatch.setattr(ex, "_resolve_runtime_target", fake_runtime_target, raising=False)
    monkeypatch.setattr(ex, "_resolve_locator_and_box", fake_resolve, raising=False)
    monkeypatch.setattr(ex, "_locator", lambda t: object(), raising=False)

    res = await ex._point(BrowserCue(op="point", target="text=NotThere"))
    assert res.ok is True and res.skipped is True and res.detail == "point_no_box"


# ─── 2026-05-28: `back` cue with target-URL fallback ───────────────────────


@pytest.mark.asyncio
async def test_back_with_no_target_returns_no_history_when_history_empty(monkeypatch):
    """Pure go-back (no target) preserves existing behavior: if there's
    no history entry to return to, the executor reports no_history and
    the page stays put. Used by the visit_link round-trip when the
    external page click was a no-op."""
    from showrunner.cues import BrowserCue

    class _FakePage:
        url = "https://github.com/foo/bar"
        async def go_back(self, **kw):
            return None  # no history

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC()

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(type(ex), "page", property(lambda self: _FakePage()), raising=False)
    monkeypatch.setattr(ex, "_inject_overlay", noop, raising=False)
    monkeypatch.setattr(ex, "_settle_after_page_change", noop, raising=False)

    res = await ex._back(BrowserCue(op="back"))
    assert res.ok is True
    assert res.detail == "no_history"


@pytest.mark.asyncio
async def test_back_cutaway_return_uses_fast_settle_but_target_back_does_not(monkeypatch):
    """Option 1 (2026-06-01): the cutaway return (no-target `back` auto-paired
    after visit_link/inspect_link) must settle FAST — skip the ~2.5s README-await
    and ~0.5s wander so the next scene's cues don't queue ~3s behind a slow back.
    A target-bearing `back` (e.g. trending return, which may fallback-navigate to
    a fresh repo) keeps the full settle."""
    from showrunner.cues import BrowserCue

    class _FakePage:
        url = "https://github.com/trending"
        async def go_back(self, **kw):
            return object()  # history exists; lands on a URL

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC()

    settle_fast_flags: list[bool] = []

    async def noop(*a, **kw):
        return None

    async def record_settle(*a, **kw):
        settle_fast_flags.append(bool(kw.get("fast", False)))

    monkeypatch.setattr(type(ex), "page", property(lambda self: _FakePage()), raising=False)
    monkeypatch.setattr(ex, "_inject_overlay", noop, raising=False)
    monkeypatch.setattr(ex, "_settle_after_page_change", record_settle, raising=False)

    # Cutaway return: no target → fast settle.
    await ex._back(BrowserCue(op="back"))
    assert settle_fast_flags == [True]

    # Target-bearing back that lands on target → full (non-fast) settle.
    settle_fast_flags.clear()
    await ex._back(BrowserCue(op="back", target="https://github.com/trending"))
    assert settle_fast_flags == [False]


@pytest.mark.asyncio
async def test_back_with_target_navigates_when_no_history(monkeypatch):
    """Regression for 2026-05-28: when `cue.target` is set, a no_history
    result must fall through to a hard navigate.

    Without this, the trending_browse scene's `back` from a fresh ruff
    page (where /trending was visited only in the HIDDEN preflight
    executor, not the visible browser) returned no_history, the page
    didn't change, and all 3 downstream point cues fired against the
    wrong DOM and silently `offscreen_skip`ped — eventually the
    divergence guard dropped 6 stop-slop scenes mid-episode."""
    from showrunner.cues import BrowserCue

    class _FakePage:
        url = "https://github.com/foo/bar"
        navigated_to: str | None = None

        async def go_back(self, **kw):
            return None  # no history

        async def goto(self, url, **kw):
            type(self).navigated_to = url
            type(self).url = url

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC()

    async def noop(*a, **kw):
        return None

    fake_page = _FakePage()
    monkeypatch.setattr(type(ex), "page", property(lambda self: fake_page), raising=False)
    monkeypatch.setattr(ex, "_inject_overlay", noop, raising=False)
    monkeypatch.setattr(ex, "_settle_after_page_change", noop, raising=False)

    res = await ex._back(BrowserCue(op="back", target="https://github.com/trending"))
    assert res.ok is True
    assert _FakePage.navigated_to == "https://github.com/trending"
    assert "fallback_navigate" in res.detail
    assert "no_history" in res.detail


@pytest.mark.asyncio
async def test_back_with_target_succeeds_when_back_lands_on_target(monkeypatch):
    """The happy path: go_back lands on the expected target URL. No
    fallback navigate fires, the existing smooth-back animation is
    preserved."""
    from showrunner.cues import BrowserCue

    class _FakeResponse:
        ok = True

    class _FakePage:
        url_after_back = "https://github.com/trending"
        navigated_to: str | None = None

        @property
        def url(self):
            return type(self).url_after_back

        async def go_back(self, **kw):
            return _FakeResponse()

        async def goto(self, url, **kw):
            type(self).navigated_to = url

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC()

    async def noop(*a, **kw):
        return None

    fake_page = _FakePage()
    monkeypatch.setattr(type(ex), "page", property(lambda self: fake_page), raising=False)
    monkeypatch.setattr(ex, "_inject_overlay", noop, raising=False)
    monkeypatch.setattr(ex, "_settle_after_page_change", noop, raising=False)

    res = await ex._back(BrowserCue(op="back", target="https://github.com/trending"))
    assert res.ok is True
    assert _FakePage.navigated_to is None  # no fallback navigate
    assert res.detail == "https://github.com/trending"


@pytest.mark.asyncio
async def test_back_with_target_navigates_when_back_lands_on_wrong_url(monkeypatch):
    """If go_back returns a response (history exists) but lands on a
    URL that isn't the target (browser has multi-step history), still
    fall through to navigate. Otherwise the avatar could end up two or
    three pages back from where we wanted."""
    from showrunner.cues import BrowserCue

    class _FakeResponse:
        ok = True

    class _FakePage:
        url_after_back = "https://github.com/some/other-page"
        navigated_to: str | None = None

        @property
        def url(self):
            return type(self).url_after_back

        async def go_back(self, **kw):
            return _FakeResponse()

        async def goto(self, url, **kw):
            type(self).navigated_to = url
            type(self).url_after_back = url

    ex = browser_executor.BrowserExecutor.__new__(browser_executor.BrowserExecutor)
    ex._cfg = _BEC()

    async def noop(*a, **kw):
        return None

    fake_page = _FakePage()
    monkeypatch.setattr(type(ex), "page", property(lambda self: fake_page), raising=False)
    monkeypatch.setattr(ex, "_inject_overlay", noop, raising=False)
    monkeypatch.setattr(ex, "_settle_after_page_change", noop, raising=False)

    res = await ex._back(BrowserCue(op="back", target="https://github.com/trending"))
    assert res.ok is True
    assert _FakePage.navigated_to == "https://github.com/trending"
    assert "fallback_navigate" in res.detail
    assert "landed_on" in res.detail


# ─── Q7 (2026-06-01): heading-anchor cursor lands on the words, not the 🔗 ──

def test_is_heading_anchor_target() -> None:
    from showrunner.browser_executor import _is_heading_anchor_target
    assert _is_heading_anchor_target("css=#user-content-installation")
    assert _is_heading_anchor_target("#user-content-x")
    assert not _is_heading_anchor_target("text=Installation")
    assert not _is_heading_anchor_target("css=#some-other-id")
    assert not _is_heading_anchor_target(None)


@pytest.mark.asyncio
async def test_heading_text_box_retargets_off_anchor_icon() -> None:
    """A `#user-content-<slug>` heading-link anchor resolves to the empty
    `<a class="anchor">` (the 🔗 icon, ~1px wide). `_heading_text_box_or`
    retargets to the heading TEXT box so the cursor lands on the words."""
    from showrunner.browser_executor import BrowserExecutor

    ex = BrowserExecutor.__new__(BrowserExecutor)
    heading_box = {"x": 40.0, "y": 200.0, "width": 180.0, "height": 28.0}
    anchor_box = {"x": 24.0, "y": 200.0, "width": 1.0, "height": 16.0}

    class _Cand:
        async def evaluate(self, _js):
            return dict(heading_box)

    class _CandNone:
        async def evaluate(self, _js):
            return None

    # Heading anchor → use the heading text box (wide), not the 1px icon box.
    out = await ex._heading_text_box_or(_Cand(), "css=#user-content-installation", dict(anchor_box))
    assert out["width"] == 180.0 and out["x"] == 40.0

    # Non-heading target → box unchanged.
    out2 = await ex._heading_text_box_or(_Cand(), "text=Installation", dict(anchor_box))
    assert out2 == anchor_box

    # evaluate yields nothing (detached/odd DOM) → fall back to the anchor box.
    out3 = await ex._heading_text_box_or(_CandNone(), "css=#user-content-x", dict(anchor_box))
    assert out3 == anchor_box


def test_config_color_scheme_defaults_dark() -> None:
    """2026-06-01: lock the emulated color scheme so GitHub doesn't flash
    dark↔white on nav. Default 'dark' (reads better on stream)."""
    assert _BEC().color_scheme == "dark"
