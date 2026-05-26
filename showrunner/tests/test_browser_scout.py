import pytest

from showrunner.browser_scout import ScoutLimits, _clean_text, _limit_unique, _truncate, snapshot_page


class FakeLocator:
    def __init__(self, *, text: str = "", buttons: list[str] | None = None, fail: bool = False):
        self._text = text
        self._buttons = buttons or []
        self._fail = fail

    async def inner_text(self, timeout: int = 0) -> str:
        if self._fail:
            raise RuntimeError("body unavailable")
        return self._text

    async def evaluate_all(self, script: str, max_buttons: int):
        if self._fail:
            raise RuntimeError("buttons unavailable")
        return self._buttons[:max_buttons]


class FakePage:
    def __init__(self, *, body: str, buttons: list[str], fail: bool = False):
        self.url = "https://example.com/article"
        self._body = body
        self._buttons = buttons
        self._fail = fail

    async def title(self) -> str:
        return " Example   Title "

    def locator(self, selector: str) -> FakeLocator:
        if selector == "body":
            return FakeLocator(text=self._body, fail=self._fail)
        return FakeLocator(buttons=self._buttons, fail=self._fail)

    async def evaluate(self, script: str, *args):
        if self._fail:
            raise RuntimeError("viewport unavailable")
        if "role" in script and "selector" in script:
            return [
                {"role": "link", "text": "Repo title", "selector": "text=Repo title", "region": "top-left"},
                {"role": "button", "text": "Star", "selector": "role=button:Star", "region": "top-right"},
            ]
        if "pages_above" in script and "can_scroll_down" in script:
            return {
                "scroll_y": 720,
                "viewport_height": 800,
                "pixels_above": 720,
                "pixels_below": 1600,
                "pages_above": 0.9,
                "pages_below": 2.0,
                "vertical_percent": 31.0,
                "can_scroll_up": True,
                "can_scroll_down": True,
            }
        return "Viewport only text"


def test_clean_text_collapses_whitespace() -> None:
    assert _clean_text(" hello\n\n world\t ") == "hello world"


def test_truncate_adds_ellipsis_within_limit() -> None:
    assert _truncate("abcdef", 4) == "abc..."


def test_limit_unique_preserves_first_case_insensitive_match() -> None:
    assert _limit_unique(["Accept", "accept", "", "Reject"], 3) == ["Accept", "Reject"]


@pytest.mark.asyncio
async def test_snapshot_page_returns_compact_page_state() -> None:
    page = FakePage(body="Hello\nworld " * 100, buttons=["Accept all", "Accept all", "Reject all"])

    snapshot = await snapshot_page(page, ScoutLimits(max_text_chars=32, max_buttons=8))

    assert snapshot.url == "https://example.com/article"
    assert snapshot.title == "Example Title"
    assert snapshot.visible_text.endswith("...")
    assert snapshot.viewport_text == "Viewport only text"
    assert snapshot.viewport_elements == (
        {"role": "link", "text": "Repo title", "selector": "text=Repo title", "region": "top-left"},
        {"role": "button", "text": "Star", "selector": "role=button:Star", "region": "top-right"},
    )
    assert snapshot.visible_buttons == ("Accept all", "Reject all")
    assert snapshot.scroll_state["pages_below"] == 2.0
    assert snapshot.scroll_state["can_scroll_down"] is True


@pytest.mark.asyncio
async def test_snapshot_page_tolerates_locator_failures() -> None:
    snapshot = await snapshot_page(FakePage(body="ignored", buttons=["Accept"], fail=True))

    assert snapshot.visible_text == ""
    assert snapshot.viewport_text == ""
    assert snapshot.viewport_elements == ()
    assert snapshot.scroll_state == {}
    assert snapshot.visible_buttons == ()
