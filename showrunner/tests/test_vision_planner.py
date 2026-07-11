"""Tests for vision-enabled scene planning (image content block on user turn)."""

from __future__ import annotations

import base64
import json

import pytest

from showrunner.browser_director import PageSnapshot
from showrunner.llm_scene_planner import (
    LLMScenePlanner,
    ScenePlannerContext,
    build_user_turn_content,
)
from showrunner.memory import PromptMemory


class _RecordingClient:
    """Captures (system, messages) from each complete() call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict]]] = []

    async def complete(self, *, system: str, messages: list[dict]) -> str:
        self.calls.append((system, list(messages)))
        return json.dumps({
            "url": "https://github.com/trending",
            "topic": "trending",
            "highlight": "Top of the trending list",
            "source_label": "GitHub trending",
        })

    async def aclose(self) -> None:
        return None


def test_build_user_turn_content_text_only_returns_single_text_block() -> None:
    blocks = build_user_turn_content(
        ScenePlannerContext(page=PageSnapshot(url="https://example.com"))
    )
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"


def test_build_user_turn_content_with_image_returns_image_then_text() -> None:
    raw = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes" * 20
    blocks = build_user_turn_content(
        ScenePlannerContext(
            page=PageSnapshot(url="https://example.com"),
            page_screenshot=raw,
            screenshot_mime="image/jpeg",
        )
    )
    assert len(blocks) == 2
    assert blocks[0]["type"] == "image"
    assert blocks[0]["source"]["media_type"] == "image/jpeg"
    assert blocks[0]["source"]["data"] == base64.b64encode(raw).decode("ascii")
    assert blocks[1]["type"] == "text"


@pytest.mark.asyncio
async def test_planner_includes_image_in_user_turn_when_screenshot_present() -> None:
    client = _RecordingClient()
    planner = LLMScenePlanner(client=client)
    png = b"\x89PNG\r\nfake-image-bytes" * 50
    context = ScenePlannerContext(
        page=PageSnapshot(url="https://github.com/trending", title="t"),
        memory=PromptMemory(current_state="", recent_summary="", long_summary="", durable_rules=""),
        page_screenshot=png,
        screenshot_mime="image/jpeg",
    )
    await planner.plan_next_scene(context)
    _system, messages = client.calls[0]
    user_content = messages[-1]["content"]
    assert isinstance(user_content, list)
    image_block = next(b for b in user_content if b["type"] == "image")
    assert image_block["source"]["data"] == base64.b64encode(png).decode("ascii")


@pytest.mark.asyncio
async def test_planner_omits_image_when_no_screenshot() -> None:
    client = _RecordingClient()
    planner = LLMScenePlanner(client=client)
    context = ScenePlannerContext(
        page=PageSnapshot(url="https://github.com/trending", title="t"),
        memory=PromptMemory(current_state="", recent_summary="", long_summary="", durable_rules=""),
        page_screenshot=None,
    )
    await planner.plan_next_scene(context)
    _system, messages = client.calls[0]
    user_content = messages[-1]["content"]
    image_blocks = [b for b in user_content if b["type"] == "image"]
    assert image_blocks == []
