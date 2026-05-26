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
    executor = SnapshotExecutor(
        [
            PageSnapshot(
                url="https://github.com/example/repo",
                title="Verify",
                visible_text="Verify you are human before continuing.",
            )
        ]
    )
    pipeline = BrowserPipeline(executor=executor, event_log=event_log)

    nav_handled = await pipeline.handle_event(
        {
            "marker_type": "CUE",
            "payload": '{"op":"navigate","target":"https://github.com/example/repo"}',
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
    assert [(cue.op, cue.target) for cue in executor.executed] == [("navigate", "https://github.com/example/repo")]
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
