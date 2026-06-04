from pathlib import Path

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.browser_executor import BrowserActionResult
from showrunner.browser_pipeline import BrowserPipeline
from showrunner.event_log import EventLog
from showrunner.events import EventType


class FakeExecutor:
    def __init__(self):
        self.executed = []
        self.page = self

    async def wait_for_timeout(self, _ms):
        return None

    async def execute(self, cue):
        self.executed.append(cue)
        return BrowserActionResult(op=cue.op, target=cue.target, ok=True, detail="fake")

    async def snapshot(self):
        return PageSnapshot(url="https://playwright.dev/docs/locators")


class SnapshotExecutor(FakeExecutor):
    def __init__(self, snapshots: list[PageSnapshot]):
        super().__init__()
        self._snapshots = snapshots

    async def snapshot(self):
        if not self._snapshots:
            return PageSnapshot(url="https://playwright.dev/docs/locators")
        return self._snapshots.pop(0)


@pytest.fixture
def event_log(tmp_path: Path):
    log = EventLog(tmp_path / "events.db")
    log.open()
    try:
        yield log
    finally:
        log.close()


@pytest.mark.asyncio
async def test_browser_pipeline_executes_cue_and_logs_action(event_log: EventLog):
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"highlight","target":"Pricing limits column"}',
            "segment_id": "seg-1",
        }
    )

    assert handled is True
    assert executor.executed[0].op == "highlight"
    events = event_log.by_type(EventType.BROWSER_ACTION)
    assert len(events) == 1
    assert events[0]["segment_id"] == "seg-1"
    assert events[0]["payload"]["cue"]["target"] == "Pricing limits column"


@pytest.mark.asyncio
async def test_browser_pipeline_mirrors_actions_to_debug_callback(event_log: EventLog):
    executor = FakeExecutor()
    mirrored = []
    pipeline = BrowserPipeline(
        executor=executor,
        event_log=event_log,
        on_debug_event=mirrored.append,
    )

    handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"point","target":"README"}',
            "segment_id": "seg-debug",
        }
    )

    assert handled is True
    assert len(mirrored) == 1
    assert mirrored[0].type == EventType.BROWSER_ACTION
    assert mirrored[0].payload["cue"]["target"] == "README"


@pytest.mark.asyncio
async def test_browser_pipeline_ignores_non_action_marker(event_log: EventLog):
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    handled = await pipeline.handle_event({"marker_type": "SEG_END", "segment_id": "seg-1"})

    assert handled is False
    assert executor.executed == []


@pytest.mark.asyncio
async def test_browser_pipeline_logs_bad_cue_without_raising(event_log: EventLog):
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    handled = await pipeline.handle_event({"marker_type": "CUE", "payload": "{bad", "segment_id": "seg-1"})

    assert handled is False
    assert executor.executed == []
    events = event_log.by_type(EventType.ERROR)
    assert len(events) == 1
    assert events[0]["segment_id"] == "seg-1"
    assert "valid JSON" in events[0]["payload"]["error"]


@pytest.mark.asyncio
async def test_browser_pipeline_auto_dismisses_safe_cookie_banner_after_navigation(event_log: EventLog):
    executor = SnapshotExecutor(
        [
            PageSnapshot(
                url="https://playwright.dev/docs/locators",
                visible_text="We use cookies for analytics.",
                visible_buttons=("Accept all", "Reject all"),
            )
        ]
    )
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"navigate","target":"https://playwright.dev/docs/locators"}',
            "segment_id": "seg-cookie",
        }
    )

    assert handled is True
    assert [(cue.op, cue.target) for cue in executor.executed] == [
        ("navigate", "https://playwright.dev/docs/locators"),
        ("click", "role=button:Reject all"),
    ]
    actions = event_log.by_type(EventType.BROWSER_ACTION)
    assert actions[0]["payload"]["marker_type"] == "AUTO"
    assert actions[0]["payload"]["kind"] == "cookie_banner"


@pytest.mark.asyncio
async def test_browser_pipeline_blocks_remaining_actions_after_navigation_challenge(event_log: EventLog):
    # A genuine challenge on a NON-green (yellow) host — green-tier captcha is now
    # treated as a README-content false positive (2026-06-03), so the block path
    # must be exercised off the whitelist to fire.
    executor = SnapshotExecutor(
        [
            PageSnapshot(
                url="https://unknown-demo.example.org/app",
                title="Verify",
                visible_text="Verify you are human before continuing.",
            )
        ]
    )
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    nav_handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"navigate","target":"https://unknown-demo.example.org/app"}',
            "segment_id": "seg-blocked",
        }
    )
    click_handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"click","target":"role=button:Star"}',
            "segment_id": "seg-blocked",
        }
    )

    assert nav_handled is True
    assert click_handled is False
    assert [(cue.op, cue.target) for cue in executor.executed] == [("navigate", "https://unknown-demo.example.org/app")]
    errors = list(reversed(event_log.by_type(EventType.ERROR)))
    assert [error["payload"]["kind"] for error in errors] == ["page_blocked_after_navigation", "skipped_blocked_segment"]
    assert errors[0]["payload"]["blockers"] == ["captcha"]


@pytest.mark.asyncio
async def test_browser_pipeline_auto_closes_safe_ad_overlay_after_navigation(event_log: EventLog):
    executor = SnapshotExecutor(
        [
            PageSnapshot(
                url="https://playwright.dev/docs/locators",
                visible_text="Advertisement",
                visible_buttons=("Close",),
            )
        ]
    )
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"navigate","target":"https://playwright.dev/docs/locators"}',
            "segment_id": "seg-overlay",
        }
    )

    assert handled is True
    assert [(cue.op, cue.target) for cue in executor.executed] == [
        ("navigate", "https://playwright.dev/docs/locators"),
        ("click", "role=button:Close"),
    ]
    assert event_log.by_type(EventType.BROWSER_ACTION)[0]["payload"]["kind"] == "ad_overlay"


@pytest.mark.asyncio
async def test_browser_pipeline_blocks_remaining_actions_when_overlay_has_no_safe_close(event_log: EventLog):
    executor = SnapshotExecutor(
        [
            PageSnapshot(
                url="https://playwright.dev/docs/locators",
                visible_text="Advertisement",
                visible_buttons=("Learn more",),
            )
        ]
    )
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    nav_handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"navigate","target":"https://playwright.dev/docs/locators"}',
            "segment_id": "seg-overlay-blocked",
        }
    )
    highlight_handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"highlight","target":"Locators"}',
            "segment_id": "seg-overlay-blocked",
        }
    )

    assert nav_handled is True
    assert highlight_handled is False
    assert [(cue.op, cue.target) for cue in executor.executed] == [("navigate", "https://playwright.dev/docs/locators")]
    errors = list(reversed(event_log.by_type(EventType.ERROR)))
    assert [error["payload"]["kind"] for error in errors] == ["overlay_without_safe_close", "skipped_blocked_segment"]


@pytest.mark.asyncio
async def test_stale_point_cue_skipped_but_recorded(event_log: EventLog):
    """#2 secondary (2026-05-31): a NON-page-changing cue that has fallen past
    the freshness cap is skipped (cursor not moved seconds late) but RECORDED as
    resolved + logged, so segment accounting still completes. Cosmetic only."""
    import time
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log, max_cue_lag_ms=2500.0)
    stale_at = (time.time() * 1000.0) - 5000.0  # 5s behind → past the 2.5s cap
    handled = await pipeline.handle_event({
        "marker_type": "CUE",
        "payload": '{"op":"point","target":"some-repo card"}',
        "segment_id": "seg-1",
        "at_wall_ms": stale_at,
    })
    assert handled is True
    assert executor.executed == []                      # cursor move SKIPPED
    evs = event_log.by_type(EventType.BROWSER_ACTION)
    assert evs[-1]["payload"]["detail"] == "skipped_stale"
    assert evs[-1]["payload"]["marker_type"] == "CUE"   # still counts toward completion


@pytest.mark.asyncio
async def test_stale_page_changing_cue_is_never_skipped(event_log: EventLog):
    """Page-changing cues (here: back) must NEVER be skipped, even when stale —
    they move the page, not just the cursor."""
    import time
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log, max_cue_lag_ms=2500.0)
    stale_at = (time.time() * 1000.0) - 5000.0
    handled = await pipeline.handle_event({
        "marker_type": "CUE",
        "payload": '{"op":"back"}',
        "segment_id": "seg-1",
        "at_wall_ms": stale_at,
    })
    assert handled is True
    assert executor.executed and executor.executed[0].op == "back"   # ALWAYS executes


@pytest.mark.asyncio
async def test_fresh_point_cue_executes_normally(event_log: EventLog):
    """A fresh (in-cap) point cue executes — the gate only catches stale ones."""
    import time
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log, max_cue_lag_ms=2500.0)
    handled = await pipeline.handle_event({
        "marker_type": "CUE",
        "payload": '{"op":"point","target":"x"}',
        "segment_id": "seg-1",
        "at_wall_ms": time.time() * 1000.0,
    })
    assert handled is True
    assert executor.executed and executor.executed[0].op == "point"


@pytest.mark.asyncio
async def test_pipeline_survives_a_cue_that_raises_unexpectedly(event_log: EventLog):
    """INVARIANT: a cue failure is cosmetic — an unexpected exception inside a
    cue must NOT kill the pipeline (which would freeze the cursor for the rest
    of the run). run() logs and continues to the next marker."""
    class _BoomThenOk(FakeExecutor):
        def __init__(self):
            super().__init__()
            self.calls = 0
        async def execute(self, cue):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("raw playwright blew up")  # not a BrowserActionError
            return await super().execute(cue)

    executor = _BoomThenOk()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    async def _events():
        yield {"marker_type": "CUE", "payload": '{"op":"point","target":"a"}', "segment_id": "s"}
        yield {"marker_type": "CUE", "payload": '{"op":"point","target":"b"}', "segment_id": "s"}

    # Must NOT raise — the pipeline absorbs the first cue's crash and runs the 2nd.
    await pipeline.run(_events())
    assert executor.calls == 2
    assert executor.executed and executor.executed[-1].target == "b"


@pytest.mark.asyncio
async def test_cue_lifecycle_logs_real_lag_when_at_wall_ms_present(event_log, caplog):
    """Timing fix #4 (2026-06-01): with the marker's wall-clock fire instant
    plumbed through (at_wall_ms), the cue_lifecycle line logs a NUMERIC lag_ms
    instead of `lag_ms=?` — so marker→exec lag is measurable from showrunner.log
    directly, not only from the secondary trace SSE."""
    import logging
    import time as _t
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)
    fired = _t.time() * 1000.0 - 1500.0  # marker fired 1.5s ago
    with caplog.at_level(logging.INFO, logger="showrunner.browser_pipeline"):
        await pipeline.handle_event({
            "marker_type": "CUE",
            "payload": '{"op":"point","target":"x"}',
            "segment_id": "seg-1",
            "at_wall_ms": fired,
        })
    line = next(m for m in (r.getMessage() for r in caplog.records) if "cue_lifecycle" in m)
    assert "lag_ms=?" not in line
    # ~1500ms lag, computed from at_wall_ms (allow scheduler slack).
    import re as _re
    m = _re.search(r"lag_ms=([0-9.]+)", line)
    assert m and 1400.0 <= float(m.group(1)) <= 1700.0


@pytest.mark.asyncio
async def test_post_nav_grace_keeps_first_cue_that_2500_would_skip(event_log, monkeypatch):
    """FIX 1 #2 (2026-06-01): a point cue ~6s behind its word would normally be
    skipped (cap 2500ms), but right after a page-changing op the post-nav grace
    raises the cap so the first cursor move still lands instead of pointing at
    nothing while the host names the new page."""
    import time as _t
    executor = FakeExecutor()
    pipeline = BrowserPipeline(
        executor=executor, event_log=event_log,
        max_cue_lag_ms=2500.0, post_nav_cue_lag_ms=8000.0, post_nav_grace_sec=12.0,
    )
    # A `back` (page-changing) just executed → opens the grace window.
    await pipeline.handle_event({"marker_type": "CUE", "segment_id": "s",
                                 "payload": '{"op":"back"}'})
    # A point cue fired 6s ago (>2500ms cap, <8000ms post-nav cap) → must NOT skip.
    await pipeline.handle_event({
        "marker_type": "CUE", "segment_id": "s",
        "payload": '{"op":"point","target":"text=Microsoft"}',
        "at_wall_ms": _t.time() * 1000.0 - 6000.0,
    })
    ops = [c.op for c in executor.executed]
    assert "point" in ops, "post-nav point should execute, not skip"
    actions = event_log.by_type(EventType.BROWSER_ACTION)
    assert not any(a["payload"].get("detail") == "skipped_stale" for a in actions)


@pytest.mark.asyncio
async def test_stale_skip_still_fires_outside_grace_window(event_log):
    """Outside the post-nav grace, the normal 2500ms freshness cap still skips a
    badly-backlogged point cue (the grace is bounded, not a blanket raise)."""
    import time as _t
    executor = FakeExecutor()
    pipeline = BrowserPipeline(executor=executor, event_log=event_log, max_cue_lag_ms=2500.0)
    # No page change → grace window not open → 6s-late point is skipped.
    handled = await pipeline.handle_event({
        "marker_type": "CUE", "segment_id": "s",
        "payload": '{"op":"point","target":"text=x"}',
        "at_wall_ms": _t.time() * 1000.0 - 6000.0,
    })
    assert handled is True
    actions = event_log.by_type(EventType.BROWSER_ACTION)
    assert any(a["payload"].get("detail") == "skipped_stale" for a in actions)
    assert not executor.executed  # the point never ran
